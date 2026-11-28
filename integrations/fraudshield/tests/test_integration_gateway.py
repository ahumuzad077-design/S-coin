from __future__ import annotations

import json
import math
import secrets
import subprocess
import sys
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.tenancy import Role
from app.core.tenant_store import TenantDataStore
from app.core.network_worker import ensure_network_outbox, process_one_network_job
from app.onboarding_api import ensure_onboarding_schema
from app.gateway import (
    ConnectorInactive,
    connector_secret_candidates,
    finalize_gateway_secret_rotation,
    gateway_secret_fingerprint,
    get_active_connector,
    prepare_gateway_secret_rotation,
    register_connector,
    reserve_gateway_request,
    reserve_nonce,
    revoke_connector,
    secret_environment_name,
    next_secret_environment_name,
    sign_request,
)
from app.main import app
from app.tenant_api import get_store




def test_gateway_provisioning_script_imports_from_outside_repository_root(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts" / "provision_gateway_connector.py"
    result = subprocess.run(
        [sys.executable, str(script), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert "--tenant-id" in result.stdout
    assert "--connector-id" in result.stdout
    assert "--validity-days" in result.stdout

    rotation_script = Path(__file__).resolve().parents[1] / "scripts" / "prepare_gateway_secret_rotation.py"
    rotation_result = subprocess.run(
        [sys.executable, str(rotation_script), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert rotation_result.returncode == 0, rotation_result.stderr
    assert "--connector-id" in rotation_result.stdout
    assert "--actor-id" in rotation_result.stdout

    finalize_script = Path(__file__).resolve().parents[1] / "scripts" / "finalize_gateway_secret_rotation.py"
    finalize_result = subprocess.run(
        [sys.executable, str(finalize_script), "--help"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert finalize_result.returncode == 0, finalize_result.stderr
    assert "--connector-id" in finalize_result.stdout
    assert "--actor-id" in finalize_result.stdout


@pytest.fixture
def gateway_setup(tmp_path, monkeypatch):
    store = TenantDataStore(tmp_path / "gateway-test.db")
    store.initialize()
    store.create_tenant("tenant-bank-a", "Bank A Evaluation")
    register_connector(
        store,
        connector_id="bank-a-core",
        tenant_id="tenant-bank-a",
        source_system="corebanking.adapter1",
        provisioned_by="test-operator",
    )
    secret = secrets.token_urlsafe(48)
    monkeypatch.setenv(secret_environment_name("bank-a-core"), secret)
    admin_key = store.issue_credential(
        tenant_id="tenant-bank-a",
        actor_id="tenant-admin-1",
        role=Role.TENANT_ADMIN,
        label="gateway test admin",
    )
    app.dependency_overrides[get_store] = lambda: store
    client = TestClient(app)
    yield store, client, secret, admin_key
    app.dependency_overrides.pop(get_store, None)


def event_body(event_id: str | None = None) -> bytes:
    payload = {
        "event_id": event_id or str(uuid4()),
        "event_type": "banking.transaction",
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "subject_ref": "opaque-customer-ref-001",
        "attributes": {
            "amount_minor": 250000,
            "currency": "UGX",
            "new_beneficiary": False,
            "velocity_1h": 1,
            "device_shared": False,
            "geo_mismatch": False,
        },
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def signed_headers(
    secret: str,
    body: bytes,
    *,
    connector_id: str = "bank-a-core",
    nonce: str | None = None,
    timestamp: str | None = None,
    path: str | None = None,
):
    path = path or f"/api/v1/gateway/{connector_id}/events"
    ts = timestamp or str(int(time.time()))
    request_nonce = nonce or secrets.token_urlsafe(24)
    signature = sign_request(
        secret,
        method="POST",
        path=path,
        timestamp=ts,
        nonce=request_nonce,
        body=body,
    )
    return {
        "Content-Type": "application/json",
        "X-FraudShield-Timestamp": ts,
        "X-FraudShield-Nonce": request_nonce,
        "X-FraudShield-Signature": signature,
    }


def test_tenant_admin_can_read_and_update_own_gateway_limit_policy_with_audit(gateway_setup):
    store, client, _, admin_key = gateway_setup
    headers = {"Authorization": f"Bearer {admin_key}"}

    initial = client.get("/api/v1/gateway/limits", headers=headers)
    assert initial.status_code == 200
    assert initial.json()["source"] == "platform_default"
    assert initial.json()["effective"] == {
        "requests_per_minute": 600,
        "daily_quota": 100000,
    }

    updated = client.put(
        "/api/v1/gateway/limits",
        headers=headers,
        json={"requests_per_minute": 25, "daily_quota": 5000},
    )
    assert updated.status_code == 200
    result = updated.json()
    assert result["source"] == "tenant_policy"
    assert result["configured"]["requests_per_minute"] == 25
    assert result["configured"]["daily_quota"] == 5000
    assert result["effective"] == {
        "requests_per_minute": 25,
        "daily_quota": 5000,
    }
    assert result["configured"]["updated_by"] == "tenant-admin-1"

    connection = store.connect()
    try:
        audit = connection.execute(
            """
            SELECT actor_id, action, entity_ref, details_json
            FROM enterprise_tenant_audit
            WHERE tenant_id=? AND action='GATEWAY_LIMIT_POLICY_UPDATED'
            ORDER BY audit_id DESC LIMIT 1
            """,
            ("tenant-bank-a",),
        ).fetchone()
    finally:
        connection.close()
    assert audit is not None
    assert audit["actor_id"] == "tenant-admin-1"
    assert audit["entity_ref"] == "gateway-rate-limits"
    assert json.loads(audit["details_json"])["configured"] == {
        "requests_per_minute": 25,
        "daily_quota": 5000,
    }


def test_gateway_limit_policy_cannot_exceed_platform_ceilings(gateway_setup):
    _, client, _, admin_key = gateway_setup
    response = client.put(
        "/api/v1/gateway/limits",
        headers={"Authorization": f"Bearer {admin_key}"},
        json={"requests_per_minute": 601, "daily_quota": 100001},
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "INVALID_GATEWAY_LIMIT_POLICY"

    unchanged = client.get(
        "/api/v1/gateway/limits",
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert unchanged.status_code == 200
    assert unchanged.json()["source"] == "platform_default"


def test_gateway_limit_policy_requires_integration_manage_permission(gateway_setup):
    store, client, _, _ = gateway_setup
    analyst_key = store.issue_credential(
        tenant_id="tenant-bank-a",
        actor_id="bank-analyst",
        role=Role.ANALYST,
        label="gateway policy permission test",
    )
    response = client.put(
        "/api/v1/gateway/limits",
        headers={"Authorization": f"Bearer {analyst_key}"},
        json={"requests_per_minute": 20, "daily_quota": 1000},
    )
    assert response.status_code == 403


def test_gateway_limit_policies_are_enforced_and_isolated_by_bank_tenant(
    gateway_setup, monkeypatch
):
    fixed_now = datetime(2026, 11, 8, 10, 15, 20, tzinfo=timezone.utc)
    monkeypatch.setattr("app.gateway.utc_now", lambda: fixed_now)
    fixed_timestamp = str(int(fixed_now.timestamp()))
    store, client, secret_a, admin_key_a = gateway_setup
    store.create_tenant("tenant-bank-b", "Bank B Evaluation")
    register_connector(
        store,
        connector_id="bank-b-core",
        tenant_id="tenant-bank-b",
        source_system="corebanking.adapter2",
        provisioned_by="test-operator",
    )
    secret_b = secrets.token_urlsafe(48)
    monkeypatch.setenv(secret_environment_name("bank-b-core"), secret_b)
    admin_key_b = store.issue_credential(
        tenant_id="tenant-bank-b",
        actor_id="tenant-admin-b",
        role=Role.TENANT_ADMIN,
        label="bank b gateway admin",
    )

    policy_a = client.put(
        "/api/v1/gateway/limits",
        headers={"Authorization": f"Bearer {admin_key_a}"},
        json={"requests_per_minute": 1, "daily_quota": 10},
    )
    policy_b = client.put(
        "/api/v1/gateway/limits",
        headers={"Authorization": f"Bearer {admin_key_b}"},
        json={"requests_per_minute": 2, "daily_quota": 10},
    )
    assert policy_a.status_code == 200
    assert policy_b.status_code == 200

    first_a_body = event_body()
    first_a = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=first_a_body,
        headers=signed_headers(secret_a, first_a_body, timestamp=fixed_timestamp),
    )
    limited_a_body = event_body()
    limited_a = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=limited_a_body,
        headers=signed_headers(secret_a, limited_a_body, timestamp=fixed_timestamp),
    )
    assert first_a.status_code == 202
    assert limited_a.status_code == 429

    accepted_b = []
    for _ in range(2):
        body = event_body()
        accepted_b.append(
            client.post(
                "/api/v1/gateway/bank-b-core/events",
                content=body,
                headers=signed_headers(secret_b, body, connector_id="bank-b-core", timestamp=fixed_timestamp),
            )
        )
    third_b_body = event_body()
    third_b = client.post(
        "/api/v1/gateway/bank-b-core/events",
        content=third_b_body,
        headers=signed_headers(secret_b, third_b_body, connector_id="bank-b-core", timestamp=fixed_timestamp),
    )
    assert [response.status_code for response in accepted_b] == [202, 202]
    assert third_b.status_code == 429


def test_signed_bank_event_is_tenant_bound_and_source_is_server_derived(gateway_setup):
    store, client, secret, admin_key = gateway_setup
    body = event_body()
    response = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=body,
        headers=signed_headers(secret, body),
    )
    assert response.status_code == 202
    result = response.json()
    assert result["status"] == "accepted"
    assert result["tenant_id"] == "tenant-bank-a"
    assert result["source_system"] == "corebanking.adapter1"
    assert result["gateway"]["signature_scheme"] == "HMAC-SHA256 v1"
    assert result["latency_target_ms"] == 186
    assert result["service_objective_ms"] == 200
    assert result["processing_ms"] >= 0
    assert response.headers["X-FraudShield-Processing-Ms"]
    assert float(response.headers["X-FraudShield-Processing-Ms"]) == result["processing_ms"]
    event = client.get(
        f"/api/v1/events/{result['event_id']}",
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert event.status_code == 200
    assert event.json()["source"] == "corebanking.adapter1"
    connectors = client.get(
        "/api/v1/gateway/connectors",
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert connectors.status_code == 200
    assert connectors.json()["items"][0]["connector_id"] == "bank-a-core"


def test_identical_business_event_retry_uses_new_nonce_and_is_idempotent(gateway_setup):
    _, client, secret, _ = gateway_setup
    body = event_body()
    first = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=body,
        headers=signed_headers(secret, body),
    )
    retry = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=body,
        headers=signed_headers(secret, body),
    )
    assert first.status_code == 202
    assert retry.status_code == 200
    assert retry.json()["status"] == "duplicate"


def test_gateway_rejects_query_strings_not_covered_by_signature(gateway_setup):
    _, client, secret, _ = gateway_setup
    body = event_body()
    response = client.post(
        "/api/v1/gateway/bank-a-core/events?source=untrusted",
        content=body,
        headers=signed_headers(secret, body),
    )
    assert response.status_code == 400
    assert response.json()["detail"]["code"] == "GATEWAY_QUERY_NOT_SUPPORTED"


def test_reused_nonce_is_rejected_and_audited_without_storing_raw_nonce(gateway_setup):
    store, client, secret, _ = gateway_setup
    body = event_body()
    headers = signed_headers(secret, body)
    assert client.post("/api/v1/gateway/bank-a-core/events", content=body, headers=headers).status_code == 202
    replay = client.post("/api/v1/gateway/bank-a-core/events", content=body, headers=headers)
    assert replay.status_code == 409
    assert replay.json()["detail"]["code"] == "GATEWAY_REPLAY_DETECTED"

    connection = store.connect()
    try:
        audit = connection.execute(
            """
            SELECT actor_id, action, details_json
            FROM enterprise_tenant_audit
            WHERE tenant_id=? AND action='GATEWAY_REPLAY_REJECTED'
            ORDER BY audit_id DESC LIMIT 1
            """,
            ("tenant-bank-a",),
        ).fetchone()
    finally:
        connection.close()
    assert audit is not None
    assert audit["actor_id"] == "connector:bank-a-core"
    assert headers["X-FraudShield-Nonce"] not in audit["details_json"]
    assert secret not in audit["details_json"]


def test_bad_signature_and_stale_timestamp_are_rejected(gateway_setup):
    _, client, secret, _ = gateway_setup
    body = event_body()
    bad = signed_headers(secret, body)
    bad["X-FraudShield-Signature"] = "v1=" + ("0" * 64)
    assert client.post("/api/v1/gateway/bank-a-core/events", content=body, headers=bad).status_code == 401

    stale_timestamp = str(int(time.time()) - 600)
    stale = signed_headers(secret, body, timestamp=stale_timestamp)
    assert client.post("/api/v1/gateway/bank-a-core/events", content=body, headers=stale).status_code == 401


def test_gateway_rejects_client_selected_tenant_or_source(gateway_setup):
    _, client, secret, _ = gateway_setup
    for field, value in (("tenant_id", "tenant-bank-b"), ("source", "untrusted-source")):
        payload = json.loads(event_body())
        payload[field] = value
        body = json.dumps(payload, separators=(",", ":")).encode()
        response = client.post(
            "/api/v1/gateway/bank-a-core/events",
            content=body,
            headers=signed_headers(secret, body),
        )
        assert response.status_code == 422


def test_gateway_rejects_disallowed_event_types_and_extra_features(gateway_setup):
    _, client, secret, _ = gateway_setup
    payload = json.loads(event_body())
    payload["event_type"] = "phishing.url"
    body = json.dumps(payload, separators=(",", ":")).encode()
    response = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=body,
        headers=signed_headers(secret, body),
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "EVENT_TYPE_NOT_ENABLED"

    payload = json.loads(event_body())
    payload["attributes"]["account_number"] = "123456789"
    body = json.dumps(payload, separators=(",", ":")).encode()
    response = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=body,
        headers=signed_headers(secret, body),
    )
    assert response.status_code == 422


def test_unknown_connector_and_revoked_connector_are_rejected(gateway_setup):
    _, client, secret, admin_key = gateway_setup
    body = event_body()
    headers = signed_headers(secret, body)
    assert client.post("/api/v1/gateway/not-registered/events", content=body, headers=headers).status_code == 401
    revoke = client.post(
        "/api/v1/gateway/connectors/bank-a-core/revoke",
        headers={"Authorization": f"Bearer {admin_key}"},
    )
    assert revoke.status_code == 200
    assert revoke.json()["status"] == "revoked"
    assert client.post("/api/v1/gateway/bank-a-core/events", content=body, headers=headers).status_code == 401


def test_connector_cannot_be_registered_without_active_tenant(gateway_setup, tmp_path):
    store, _, _, _ = gateway_setup
    with pytest.raises(ValueError, match="active tenant"):
        register_connector(
            store,
            connector_id="bank-b-core",
            tenant_id="missing-tenant",
            source_system="corebanking.adapter1",
            provisioned_by="test-operator",
        )




def test_gateway_secret_rotation_is_fingerprint_bound_time_limited_and_audited(
    gateway_setup, monkeypatch
):
    store, _, _, _ = gateway_setup
    connector_id = "bank-a-rotation-core"
    primary_env = secret_environment_name(connector_id)
    next_env = next_secret_environment_name(connector_id)
    old_secret = secrets.token_urlsafe(48)
    new_secret = secrets.token_urlsafe(48)
    fixed_now = datetime(2026, 11, 8, 10, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("app.gateway.utc_now", lambda: fixed_now)
    monkeypatch.setenv(primary_env, old_secret)

    register_connector(
        store,
        connector_id=connector_id,
        tenant_id="tenant-bank-a",
        source_system="corebanking.rotation",
        provisioned_by="platform-operator",
        secret_fingerprint=gateway_secret_fingerprint(old_secret),
    )
    initial = get_active_connector(store, connector_id)
    assert initial is not None
    assert connector_secret_candidates(connector_id, initial) == ((1, old_secret),)

    rotation = prepare_gateway_secret_rotation(
        store,
        connector_id=connector_id,
        actor_id="platform-operator",
        active_secret_fingerprint=gateway_secret_fingerprint(old_secret),
        candidate_secret_fingerprint=gateway_secret_fingerprint(new_secret),
        overlap_minutes=30,
    )
    assert rotation["active_key_version"] == 1
    assert rotation["candidate_key_version"] == 2
    assert rotation["rotation_expires_at"] == "2026-11-08T10:30:00+00:00"

    monkeypatch.setenv(next_env, new_secret)
    during_overlap = get_active_connector(store, connector_id)
    assert during_overlap is not None
    assert connector_secret_candidates(connector_id, during_overlap) == (
        (1, old_secret),
        (2, new_secret),
    )

    # A mismatching NEXT value cannot impersonate the recorded candidate.
    monkeypatch.setenv(next_env, secrets.token_urlsafe(48))
    mismatch = get_active_connector(store, connector_id)
    assert mismatch is not None
    assert connector_secret_candidates(connector_id, mismatch) == ((1, old_secret),)
    monkeypatch.setenv(next_env, new_secret)

    # Finalization is permitted only after the candidate is promoted to primary.
    monkeypatch.setenv(primary_env, new_secret)
    monkeypatch.delenv(next_env)
    finalized = finalize_gateway_secret_rotation(
        store,
        connector_id=connector_id,
        actor_id="platform-operator",
        promoted_secret_fingerprint=gateway_secret_fingerprint(new_secret),
    )
    assert finalized["active_key_version"] == 2
    assert finalized["rotation_pending"] is False
    promoted = get_active_connector(store, connector_id)
    assert promoted is not None
    assert connector_secret_candidates(connector_id, promoted) == ((2, new_secret),)

    connection = store.connect()
    try:
        audit_rows = connection.execute(
            """
            SELECT action, details_json
            FROM enterprise_tenant_audit
            WHERE tenant_id=? AND entity_ref=?
            ORDER BY audit_id
            """,
            ("tenant-bank-a", connector_id),
        ).fetchall()
    finally:
        connection.close()
    actions = [row["action"] for row in audit_rows]
    assert "GATEWAY_SECRET_ISSUED" in actions
    assert "GATEWAY_SECRET_ROTATION_PREPARED" in actions
    assert "GATEWAY_SECRET_ROTATED" in actions
    details = " ".join(row["details_json"] for row in audit_rows)
    assert old_secret not in details
    assert new_secret not in details


def test_legacy_connector_without_security_row_can_be_adopted_for_rotation(
    gateway_setup, monkeypatch
):
    store, _, _, _ = gateway_setup
    connector_id = "bank-a-legacy-connector"
    primary_env = secret_environment_name(connector_id)
    next_env = next_secret_environment_name(connector_id)
    old_secret = secrets.token_urlsafe(48)
    new_secret = secrets.token_urlsafe(48)
    fixed_now = datetime(2026, 11, 8, 12, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr("app.gateway.utc_now", lambda: fixed_now)
    monkeypatch.setenv(primary_env, old_secret)

    register_connector(
        store,
        connector_id=connector_id,
        tenant_id="tenant-bank-a",
        source_system="corebanking.legacy",
        provisioned_by="legacy-provisioning",
    )
    connection = store.connect()
    try:
        connection.execute(
            "DELETE FROM enterprise_gateway_connector_security WHERE connector_id=?",
            (connector_id,),
        )
        connection.commit()
    finally:
        connection.close()

    result = prepare_gateway_secret_rotation(
        store,
        connector_id=connector_id,
        actor_id="platform-operator",
        active_secret_fingerprint=gateway_secret_fingerprint(old_secret),
        candidate_secret_fingerprint=gateway_secret_fingerprint(new_secret),
        overlap_minutes=30,
    )
    assert result["active_key_version"] == 1
    assert result["candidate_key_version"] == 2
    adopted = get_active_connector(store, connector_id)
    assert adopted is not None
    assert adopted["active_secret_version"] == 1
    assert adopted["expires_at"] == "2027-02-06T12:00:00+00:00"
    monkeypatch.setenv(next_env, new_secret)
    assert connector_secret_candidates(connector_id, get_active_connector(store, connector_id)) == (
        (1, old_secret),
        (2, new_secret),
    )


def test_bank_connector_portal_shows_key_version_but_never_fingerprint(
    gateway_setup, monkeypatch
):
    store, client, _, admin_key = gateway_setup
    connector_id = "bank-a-visible-lifecycle"
    secret = secrets.token_urlsafe(48)
    monkeypatch.setenv(secret_environment_name(connector_id), secret)
    register_connector(
        store,
        connector_id=connector_id,
        tenant_id="tenant-bank-a",
        source_system="corebanking.portal",
        provisioned_by="platform-operator",
        secret_fingerprint=gateway_secret_fingerprint(secret),
    )
    headers = {"Authorization": f"Bearer {admin_key}"}
    tenant_list = client.get("/api/v1/gateway/connectors", headers=headers)
    assert tenant_list.status_code == 200, tenant_list.text
    tenant_item = next(
        row for row in tenant_list.json()["items"]
        if row["connector_id"] == connector_id
    )
    assert tenant_item["active_secret_version"] == 1
    assert "active_secret_fingerprint" not in tenant_item
    assert "next_secret_fingerprint" not in tenant_item

    listed = client.get("/api/v1/bank/gateway-connectors", headers=headers)
    assert listed.status_code == 200, listed.text
    item = next(row for row in listed.json()["items"] if row["connector_id"] == connector_id)
    assert item["active_secret_version"] == 1
    assert item["server_secret_configured"] is True
    assert "active_secret_fingerprint" not in item
    assert "next_secret_fingerprint" not in item

    preflight = client.get(
        f"/api/v1/bank/gateway-connectors/{connector_id}/preflight",
        headers=headers,
    )
    assert preflight.status_code == 200, preflight.text
    assert preflight.json()["active_secret_version"] == 1
    assert "active_secret_fingerprint" not in preflight.json()


def test_gateway_accepts_versioned_candidate_during_primary_slot_promotion(
    gateway_setup, monkeypatch
):
    store, client, _, _ = gateway_setup
    connector_id = "bank-a-live-rotation"
    primary_env = secret_environment_name(connector_id)
    next_env = next_secret_environment_name(connector_id)
    old_secret = secrets.token_urlsafe(48)
    candidate_secret = secrets.token_urlsafe(48)
    monkeypatch.setenv(primary_env, old_secret)

    register_connector(
        store,
        connector_id=connector_id,
        tenant_id="tenant-bank-a",
        source_system="corebanking.rotation",
        provisioned_by="platform-operator",
        secret_fingerprint=gateway_secret_fingerprint(old_secret),
    )

    first_body = event_body()
    first = client.post(
        f"/api/v1/gateway/{connector_id}/events",
        content=first_body,
        headers=signed_headers(old_secret, first_body, connector_id=connector_id),
    )
    assert first.status_code == 202, first.text

    prepare_gateway_secret_rotation(
        store,
        connector_id=connector_id,
        actor_id="platform-operator",
        active_secret_fingerprint=gateway_secret_fingerprint(old_secret),
        candidate_secret_fingerprint=gateway_secret_fingerprint(candidate_secret),
        overlap_minutes=30,
    )
    monkeypatch.setenv(next_env, candidate_secret)

    # Both recorded versions can authenticate during the controlled overlap.
    overlap_body = event_body()
    overlap_request = client.post(
        f"/api/v1/gateway/{connector_id}/events",
        content=overlap_body,
        headers=signed_headers(
            candidate_secret, overlap_body, connector_id=connector_id
        ),
    )
    assert overlap_request.status_code == 202, overlap_request.text

    # Promote the candidate to primary but retain the same value in _NEXT
    # until lifecycle metadata is finalized. The candidate must authenticate
    # throughout this operator handover window.
    monkeypatch.setenv(primary_env, candidate_secret)
    promotion_body = event_body()
    promotion_request = client.post(
        f"/api/v1/gateway/{connector_id}/events",
        content=promotion_body,
        headers=signed_headers(
            candidate_secret, promotion_body, connector_id=connector_id
        ),
    )
    assert promotion_request.status_code == 202, promotion_request.text

    finalize_gateway_secret_rotation(
        store,
        connector_id=connector_id,
        actor_id="platform-operator",
        promoted_secret_fingerprint=gateway_secret_fingerprint(candidate_secret),
    )
    # Only remove _NEXT after the new version is active in the database.
    monkeypatch.delenv(next_env)
    after_cleanup_body = event_body()
    after_cleanup = client.post(
        f"/api/v1/gateway/{connector_id}/events",
        content=after_cleanup_body,
        headers=signed_headers(
            candidate_secret, after_cleanup_body, connector_id=connector_id
        ),
    )
    assert after_cleanup.status_code == 202, after_cleanup.text

    old_body = event_body()
    old_request = client.post(
        f"/api/v1/gateway/{connector_id}/events",
        content=old_body,
        headers=signed_headers(old_secret, old_body, connector_id=connector_id),
    )
    assert old_request.status_code == 401

    new_body = event_body()
    new_request = client.post(
        f"/api/v1/gateway/{connector_id}/events",
        content=new_body,
        headers=signed_headers(
            candidate_secret, new_body, connector_id=connector_id
        ),
    )
    assert new_request.status_code == 202, new_request.text

    connection = store.connect()
    try:
        accepted_audits = connection.execute(
            """
            SELECT details_json
            FROM enterprise_tenant_audit
            WHERE tenant_id=?
              AND actor_id=?
              AND action='GATEWAY_EVENT_ACCEPTED'
            ORDER BY audit_id
            """,
            ("tenant-bank-a", f"connector:{connector_id}"),
        ).fetchall()
    finally:
        connection.close()
    used_versions = {
        json.loads(row["details_json"]).get("key_version")
        for row in accepted_audits
    }
    assert 1 in used_versions
    assert 2 in used_versions
    assert old_secret not in " ".join(row["details_json"] for row in accepted_audits)
    assert candidate_secret not in " ".join(row["details_json"] for row in accepted_audits)


def test_gateway_secret_rotation_expires_and_rejects_unrecorded_or_late_candidate(
    gateway_setup, monkeypatch
):
    store, _, _, _ = gateway_setup
    connector_id = "bank-a-expiring-rotation"
    primary_env = secret_environment_name(connector_id)
    next_env = next_secret_environment_name(connector_id)
    old_secret = secrets.token_urlsafe(48)
    candidate = secrets.token_urlsafe(48)
    fixed_now = datetime(2026, 11, 8, 11, 0, 0, tzinfo=timezone.utc)
    current = [fixed_now]
    monkeypatch.setattr("app.gateway.utc_now", lambda: current[0])
    monkeypatch.setenv(primary_env, old_secret)
    register_connector(
        store,
        connector_id=connector_id,
        tenant_id="tenant-bank-a",
        source_system="corebanking.expiry",
        provisioned_by="platform-operator",
        secret_fingerprint=gateway_secret_fingerprint(old_secret),
    )
    prepare_gateway_secret_rotation(
        store,
        connector_id=connector_id,
        actor_id="platform-operator",
        active_secret_fingerprint=gateway_secret_fingerprint(old_secret),
        candidate_secret_fingerprint=gateway_secret_fingerprint(candidate),
        overlap_minutes=5,
    )
    monkeypatch.setenv(next_env, candidate)
    pending = get_active_connector(store, connector_id)
    assert pending is not None
    assert (2, candidate) in connector_secret_candidates(connector_id, pending)

    current[0] = fixed_now.replace(minute=6)
    expired = get_active_connector(store, connector_id)
    assert expired is not None
    assert connector_secret_candidates(connector_id, expired) == ((1, old_secret),)
    with pytest.raises(ValueError, match="overlap has expired"):
        finalize_gateway_secret_rotation(
            store,
            connector_id=connector_id,
            actor_id="platform-operator",
            promoted_secret_fingerprint=gateway_secret_fingerprint(candidate),
        )


def test_legacy_connector_rejects_untracked_secondary_secret(gateway_setup, monkeypatch):
    _, client, old_secret, _ = gateway_setup
    next_name = next_secret_environment_name("bank-a-core")
    untracked_candidate = secrets.token_urlsafe(48)
    monkeypatch.setenv(secret_environment_name("bank-a-core"), old_secret)
    monkeypatch.setenv(next_name, untracked_candidate)

    # Legacy connectors keep their primary key, but a stray _NEXT value is
    # never trusted without a recorded fingerprint and bounded overlap.
    old_body = event_body()
    old_request = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=old_body,
        headers=signed_headers(old_secret, old_body),
    )
    candidate_body = event_body()
    candidate_request = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=candidate_body,
        headers=signed_headers(untracked_candidate, candidate_body),
    )
    assert old_request.status_code == 202
    assert candidate_request.status_code == 401

    # Once the candidate is deliberately promoted into the primary slot, the
    # legacy connector uses it and the previous primary stops authenticating.
    monkeypatch.setenv(secret_environment_name("bank-a-core"), untracked_candidate)
    monkeypatch.delenv(next_name)
    retired_body = event_body()
    retired = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=retired_body,
        headers=signed_headers(old_secret, retired_body),
    )
    current_body = event_body()
    current = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=current_body,
        headers=signed_headers(untracked_candidate, current_body),
    )
    assert retired.status_code == 401
    assert current.status_code == 202


def test_gateway_requires_runtime_secret_and_json_content_type(gateway_setup, monkeypatch):
    _, client, secret, _ = gateway_setup
    body = event_body()
    monkeypatch.delenv(secret_environment_name("bank-a-core"))
    missing_secret = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=body,
        headers=signed_headers(secret, body),
    )
    assert missing_secret.status_code == 503

    monkeypatch.setenv(secret_environment_name("bank-a-core"), secret)
    wrong_type_headers = signed_headers(secret, body)
    wrong_type_headers["Content-Type"] = "text/plain"
    wrong_type = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=body,
        headers=wrong_type_headers,
    )
    assert wrong_type.status_code == 415


def test_tenant_admin_permission_is_required_to_revoke(gateway_setup):
    store, client, _, _ = gateway_setup
    analyst_key = store.issue_credential(
        tenant_id="tenant-bank-a",
        actor_id="analyst-1",
        role=Role.ANALYST,
        label="read-only revocation test",
    )
    list_response = client.get(
        "/api/v1/gateway/connectors",
        headers={"Authorization": f"Bearer {analyst_key}"},
    )
    assert list_response.status_code == 403
    response = client.post(
        "/api/v1/gateway/connectors/bank-a-core/revoke",
        headers={"Authorization": f"Bearer {analyst_key}"},
    )
    assert response.status_code == 403


def test_gateway_rejects_oversized_signed_body(gateway_setup):
    _, client, secret, _ = gateway_setup
    body = b" " * (32 * 1024 + 1)
    response = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=body,
        headers=signed_headers(secret, body),
    )
    assert response.status_code == 413


def test_nonce_reservation_rechecks_connector_and_tenant_status(gateway_setup):
    store, _, _, _ = gateway_setup
    assert revoke_connector(
        store,
        tenant_id="tenant-bank-a",
        connector_id="bank-a-core",
        actor_id="tenant-admin-1",
    )
    with pytest.raises(ConnectorInactive):
        reserve_nonce(
            store,
            connector_id="bank-a-core",
            nonce=secrets.token_urlsafe(24),
            timestamp=int(time.time()),
            body=b"{}",
        )



def test_gateway_processing_telemetry_includes_assessment_reads(gateway_setup, monkeypatch):
    store, client, secret, _ = gateway_setup
    original_get_assessment = store.get_assessment

    def delayed_get_assessment(*args, **kwargs):
        time.sleep(0.03)
        return original_get_assessment(*args, **kwargs)

    monkeypatch.setattr(store, "get_assessment", delayed_get_assessment)
    body = event_body()
    response = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=body,
        headers=signed_headers(secret, body),
    )
    assert response.status_code == 202
    result = response.json()
    # Both Banking and Network assessment reads add at least 60 ms. Measuring
    # before these reads would incorrectly report a substantially lower duration.
    assert result["processing_ms"] >= 50
    assert float(response.headers["X-FraudShield-Processing-Ms"]) == result["processing_ms"]
    assert result["latency_budget_status"] == (
        "met" if result["processing_ms"] <= 200 else "exceeded"
    )



def _mark_tenant_as_sandbox_bank(store: TenantDataStore, tenant_id: str) -> None:
    ensure_onboarding_schema(store)
    now = datetime.now(timezone.utc).isoformat()
    connection = store.connect()
    try:
        connection.execute(
            """
            INSERT INTO enterprise_bank_profiles(
                tenant_id, legal_name, country_code, licence_reference,
                core_banking_platform, onboarding_status, created_at, updated_at
            ) VALUES(?, ?, 'UGA', ?, 'Synthetic Core', 'sandbox', ?, ?)
            """,
            (
                tenant_id,
                "Synthetic Bank Limited",
                f"LIC-{tenant_id}",
                now,
                now,
            ),
        )
        connection.commit()
    finally:
        connection.close()


def _event_body_with_graph_edges() -> bytes:
    payload = json.loads(event_body())
    payload["attributes"].update({
        "source_account_ref": "opaque-source-account-001",
        "beneficiary_ref": "opaque-shared-beneficiary-001",
        "new_beneficiary": True,
    })
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def test_onboarded_bank_gateway_queues_network_analysis_off_the_response_path(gateway_setup):
    store, client, secret, _ = gateway_setup
    _mark_tenant_as_sandbox_bank(store, "tenant-bank-a")
    ensure_network_outbox(store)

    body = _event_body_with_graph_edges()
    response = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=body,
        headers=signed_headers(secret, body),
    )
    assert response.status_code == 202, response.text
    result = response.json()
    assert result["network_analysis_status"] == "deferred_background"
    assert result["network_assessment"] is None
    assert result["processing_ms"] >= 0
    assert float(response.headers["X-FraudShield-Processing-Ms"]) == result["processing_ms"]

    connection = store.connect()
    try:
        stored_event = connection.execute(
            "SELECT 1 FROM enterprise_events WHERE tenant_id=? AND event_id=?",
            ("tenant-bank-a", result["event_id"]),
        ).fetchone()
        job = connection.execute(
            """
            SELECT status FROM enterprise_network_outbox
            WHERE tenant_id=? AND event_id=?
            """,
            ("tenant-bank-a", result["event_id"]),
        ).fetchone()
        graph_edges = connection.execute(
            "SELECT COUNT(*) FROM enterprise_graph_edges WHERE tenant_id=?",
            ("tenant-bank-a",),
        ).fetchone()[0]
    finally:
        connection.close()
    assert stored_event is not None
    assert job["status"] == "pending"
    assert graph_edges == 0

    assert process_one_network_job(store) is True
    assert store.network_overview("tenant-bank-a")["relationship_count"] >= 1
    connection = store.connect()
    try:
        completed = connection.execute(
            """
            SELECT status FROM enterprise_network_outbox
            WHERE tenant_id=? AND event_id=?
            """,
            ("tenant-bank-a", result["event_id"]),
        ).fetchone()
    finally:
        connection.close()
    assert completed["status"] == "completed"


def test_non_onboarded_gateway_tenant_keeps_synchronous_network_analysis(gateway_setup):
    store, client, secret, _ = gateway_setup
    body = _event_body_with_graph_edges()
    response = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=body,
        headers=signed_headers(secret, body),
    )
    assert response.status_code == 202, response.text
    assert response.json()["network_analysis_status"] == "synchronous"

    overview = store.network_overview("tenant-bank-a")
    assert overview["relationship_count"] >= 1
    connection = store.connect()
    try:
        outbox = connection.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='enterprise_network_outbox'"
        ).fetchone()[0]
    finally:
        connection.close()
    assert outbox == 0


def test_gateway_minute_rate_limit_is_per_bank_and_does_not_count_rejected_request(
    gateway_setup, monkeypatch
):
    store, client, secret, _ = gateway_setup
    fixed_now = datetime(2026, 11, 8, 10, 15, 20, tzinfo=timezone.utc)
    monkeypatch.setattr("app.gateway.utc_now", lambda: fixed_now)
    fixed_timestamp = str(int(fixed_now.timestamp()))
    monkeypatch.setenv("FRAUDSHIELD_GATEWAY_REQUESTS_PER_MINUTE", "1")
    monkeypatch.setenv("FRAUDSHIELD_GATEWAY_DAILY_QUOTA", "10")

    first_body = event_body()
    first = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=first_body,
        headers=signed_headers(secret, first_body, timestamp=fixed_timestamp),
    )
    assert first.status_code == 202
    assert first.headers["X-FraudShield-RateLimit-Minute"] == "1"
    assert first.headers["X-FraudShield-RateLimit-Remaining-Minute"] == "0"
    assert first.headers["X-FraudShield-Quota-Remaining-Daily"] == "9"

    second_body = event_body()
    limited = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=second_body,
        headers=signed_headers(secret, second_body, timestamp=fixed_timestamp),
    )
    assert limited.status_code == 429
    assert limited.json()["detail"]["code"] == "GATEWAY_RATE_LIMIT_EXCEEDED"
    assert limited.json()["detail"]["scope"] == "per_minute"
    assert 1 <= int(limited.headers["Retry-After"]) <= 60

    assert store.list_events("tenant-bank-a")["count"] == 1

    # Additional connectors for the same bank share the institution's quota.
    register_connector(
        store,
        connector_id="bank-a-secondary",
        tenant_id="tenant-bank-a",
        source_system="corebanking.adapter1.secondary",
        provisioned_by="test-operator",
    )
    secret_secondary = secrets.token_urlsafe(48)
    monkeypatch.setenv(secret_environment_name("bank-a-secondary"), secret_secondary)
    secondary_body = event_body()
    secondary = client.post(
        "/api/v1/gateway/bank-a-secondary/events",
        content=secondary_body,
        headers=signed_headers(
            secret_secondary, secondary_body, connector_id="bank-a-secondary",
            timestamp=fixed_timestamp,
        ),
    )
    assert secondary.status_code == 429
    assert secondary.json()["detail"]["code"] == "GATEWAY_RATE_LIMIT_EXCEEDED"

    # A different institution has an independent bank-wide quota.
    store.create_tenant("tenant-bank-b", "Bank B Evaluation")
    register_connector(
        store,
        connector_id="bank-b-core",
        tenant_id="tenant-bank-b",
        source_system="corebanking.adapter2",
        provisioned_by="test-operator",
    )
    secret_b = secrets.token_urlsafe(48)
    monkeypatch.setenv(secret_environment_name("bank-b-core"), secret_b)
    bank_b_body = event_body()
    bank_b = client.post(
        "/api/v1/gateway/bank-b-core/events",
        content=bank_b_body,
        headers=signed_headers(
            secret_b, bank_b_body, connector_id="bank-b-core",
            timestamp=fixed_timestamp,
        ),
    )
    assert bank_b.status_code == 202, bank_b.text
    assert bank_b.json()["tenant_id"] == "tenant-bank-b"
    assert store.list_events("tenant-bank-b")["count"] == 1


def test_invalid_signature_does_not_consume_bank_quota(gateway_setup, monkeypatch):
    _, client, secret, _ = gateway_setup
    fixed_now = datetime(2026, 11, 8, 10, 15, 20, tzinfo=timezone.utc)
    monkeypatch.setattr("app.gateway.utc_now", lambda: fixed_now)
    fixed_timestamp = str(int(fixed_now.timestamp()))
    monkeypatch.setenv("FRAUDSHIELD_GATEWAY_REQUESTS_PER_MINUTE", "1")
    monkeypatch.setenv("FRAUDSHIELD_GATEWAY_DAILY_QUOTA", "10")

    body = event_body()
    invalid_headers = signed_headers(secret, body, timestamp=fixed_timestamp)
    invalid_headers["X-FraudShield-Signature"] = "v1=" + ("0" * 64)
    rejected = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=body,
        headers=invalid_headers,
    )
    assert rejected.status_code == 401

    accepted = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=body,
        headers=signed_headers(secret, body, timestamp=fixed_timestamp),
    )
    assert accepted.status_code == 202
    assert accepted.headers["X-FraudShield-RateLimit-Remaining-Minute"] == "0"


def test_gateway_daily_quota_returns_utc_midnight_reset_and_does_not_consume_nonce(
    gateway_setup, monkeypatch
):
    _, client, secret, _ = gateway_setup
    fixed_now = datetime(2026, 11, 8, 10, 15, 20, tzinfo=timezone.utc)
    monkeypatch.setattr("app.gateway.utc_now", lambda: fixed_now)
    fixed_timestamp = str(int(fixed_now.timestamp()))
    monkeypatch.setenv("FRAUDSHIELD_GATEWAY_REQUESTS_PER_MINUTE", "10")
    monkeypatch.setenv("FRAUDSHIELD_GATEWAY_DAILY_QUOTA", "1")

    first_body = event_body()
    first = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=first_body,
        headers=signed_headers(secret, first_body, timestamp=fixed_timestamp),
    )
    assert first.status_code == 202
    assert first.headers["X-FraudShield-Quota-Remaining-Daily"] == "0"

    second_body = event_body()
    limited = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=second_body,
        headers=signed_headers(secret, second_body, timestamp=fixed_timestamp),
    )
    assert limited.status_code == 429
    detail = limited.json()["detail"]
    assert detail["code"] == "GATEWAY_DAILY_QUOTA_EXCEEDED"
    assert detail["scope"] == "daily"
    assert detail["resets_at"].endswith("T00:00:00+00:00")
    assert int(limited.headers["Retry-After"]) > 0


def test_invalid_gateway_quota_configuration_fails_closed(gateway_setup, monkeypatch):
    _, client, secret, _ = gateway_setup
    monkeypatch.setenv("FRAUDSHIELD_GATEWAY_REQUESTS_PER_MINUTE", "not-a-number")
    body = event_body()
    response = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=body,
        headers=signed_headers(secret, body),
    )
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "GATEWAY_LIMIT_CONFIGURATION_INVALID"


def test_gateway_quota_resets_on_new_utc_day_and_limited_nonce_is_not_reserved(gateway_setup):
    from app.gateway import GatewayRateLimitExceeded, reserve_gateway_request

    store, _, _, _ = gateway_setup
    first_epoch = int(datetime(2026, 11, 8, 23, 59, 58, tzinfo=timezone.utc).timestamp())
    first = reserve_gateway_request(
        store,
        connector_id="bank-a-core",
        nonce=secrets.token_urlsafe(24),
        timestamp=first_epoch,
        body=b"first-event",
        requests_per_minute=100,
        daily_quota=1,
        now_epoch=first_epoch,
    )
    assert first is not None

    retry_nonce = secrets.token_urlsafe(24)
    limited_epoch = first_epoch + 1
    with pytest.raises(GatewayRateLimitExceeded) as limited:
        reserve_gateway_request(
            store,
            connector_id="bank-a-core",
            nonce=retry_nonce,
            timestamp=limited_epoch,
            body=b"event-held-by-daily-quota",
            requests_per_minute=100,
            daily_quota=1,
            now_epoch=limited_epoch,
        )
    assert limited.value.scope == "daily"

    next_day_epoch = int(datetime(2026, 11, 9, 0, 0, 1, tzinfo=timezone.utc).timestamp())
    second = reserve_gateway_request(
        store,
        connector_id="bank-a-core",
        nonce=retry_nonce,
        timestamp=next_day_epoch,
        body=b"event-held-by-daily-quota",
        requests_per_minute=100,
        daily_quota=1,
        now_epoch=next_day_epoch,
    )
    assert second is not None
    assert second["remaining_daily"] == 0


def test_gateway_rate_limit_reservation_is_atomic_under_concurrency(gateway_setup, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from app.gateway import GatewayRateLimitExceeded, reserve_gateway_request

    store, _, _, _ = gateway_setup

    def attempt(index: int) -> str:
        try:
            reserve_gateway_request(
                store,
                connector_id="bank-a-core",
                nonce=secrets.token_urlsafe(24),
                timestamp=int(time.time()),
                body=f"event-{index}".encode(),
                requests_per_minute=3,
                daily_quota=100,
            )
            return "accepted"
        except GatewayRateLimitExceeded:
            return "limited"

    # This test validates quota serialization, not the gateway request deadline.
    # Allow the documented bounded lock wait so scheduler variance does not make
    # ten concurrent SQLite writers fail before the quota policy is evaluated.
    monkeypatch.setenv("FRAUDSHIELD_SQLITE_BUSY_TIMEOUT_MS", "150")
    with ThreadPoolExecutor(max_workers=10) as pool:
        outcomes = list(pool.map(attempt, range(10)))
    assert outcomes.count("accepted") == 3
    assert outcomes.count("limited") == 7


def test_slow_assessment_returns_generic_503_before_deadline_but_keeps_event(gateway_setup, monkeypatch):
    store, client, secret, _ = gateway_setup
    original_get_assessment = store.get_assessment
    slow_assessment_started = threading.Event()
    slow_assessment_finished = threading.Event()

    def delayed_assessment(tenant_id, event_id, *, module_key=None):
        result = original_get_assessment(
            tenant_id, event_id, module_key=module_key
        )
        if module_key == "banking":
            slow_assessment_started.set()
            # Simulate a slow response-evidence/backend read after the event
            # and rule result have already committed to the tenant database.
            time.sleep(0.24)
            slow_assessment_finished.set()
        return result

    monkeypatch.setattr(store, "get_assessment", delayed_assessment)
    body = event_body()
    event_id = json.loads(body)["event_id"]
    started = time.perf_counter()
    response = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=body,
        headers=signed_headers(secret, body),
    )
    elapsed_ms = (time.perf_counter() - started) * 1000

    assert response.status_code == 503
    result = response.json()
    assert result["status"] == "risk_unavailable"
    assert result["code"] == "SCREENING_DEADLINE_EXCEEDED"
    assert result["transaction_action"] == "REVIEW_OR_RETRY_PER_BANK_POLICY"
    assert result["risk_assessment"] is None
    assert "assessment" not in result
    assert "risk_score" not in result
    assert "tenant_id" not in result
    assert "source_system" not in result
    assert slow_assessment_started.is_set()
    assert float(response.headers["X-FraudShield-Processing-Ms"]) < 200
    assert elapsed_ms < 250

    # The transaction event is committed before the deliberately slow
    # assessment read. The API withholds the late result, but the bank can
    # safely retry the same event_id with a fresh nonce to retrieve the
    # idempotent assessment.
    persisted = store.get_event("tenant-bank-a", event_id)
    assert persisted is not None

    assert slow_assessment_finished.wait(timeout=2), "background assessment did not finish"
    monkeypatch.setattr(store, "get_assessment", original_get_assessment)
    retry = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=body,
        headers=signed_headers(secret, body),
    )
    assert retry.status_code == 200
    assert retry.json()["status"] == "duplicate"
    assert retry.json()["event_id"] == event_id


def test_connector_lease_expiry_blocks_gateway_and_atomic_nonce_reservation(
    gateway_setup,
):
    store, client, secret, _ = gateway_setup
    connection = store.connect()
    try:
        connection.execute(
            """
            UPDATE enterprise_gateway_connector_security
            SET expires_at='2026-11-07T00:00:00+00:00'
            WHERE connector_id='bank-a-core'
            """
        )
        connection.commit()
    finally:
        connection.close()

    assert get_active_connector(store, "bank-a-core") is None
    body = event_body()
    response = client.post(
        "/api/v1/gateway/bank-a-core/events",
        content=body,
        headers=signed_headers(secret, body),
    )
    assert response.status_code == 401
    assert response.json()["detail"]["code"] == "GATEWAY_AUTHENTICATION_FAILED"

    with pytest.raises(ConnectorInactive):
        reserve_gateway_request(
            store,
            connector_id="bank-a-core",
            nonce=secrets.token_urlsafe(24),
            timestamp=int(time.time()),
            body=body,
        )

    connection = store.connect()
    try:
        event_count = connection.execute(
            "SELECT COUNT(*) FROM enterprise_events WHERE tenant_id=?",
            ("tenant-bank-a",),
        ).fetchone()[0]
        nonce_count = connection.execute(
            "SELECT COUNT(*) FROM enterprise_gateway_nonces WHERE connector_id=?",
            ("bank-a-core",),
        ).fetchone()[0]
    finally:
        connection.close()
    assert event_count == 0
    assert nonce_count == 0


def test_legacy_connector_without_expiry_policy_remains_active(gateway_setup):
    store, _, _, _ = gateway_setup
    connection = store.connect()
    try:
        connection.execute(
            "DELETE FROM enterprise_gateway_connector_security WHERE connector_id=?",
            ("bank-a-core",),
        )
        connection.commit()
    finally:
        connection.close()

    assert get_active_connector(store, "bank-a-core") is not None


def test_connector_ttl_default_can_be_configured_and_invalid_values_fail_closed(
    gateway_setup, monkeypatch
):
    store, _, _, _ = gateway_setup
    monkeypatch.setenv("FRAUDSHIELD_GATEWAY_CONNECTOR_TTL_DAYS", "45")
    record = register_connector(
        store,
        connector_id="bank-a-short-lease",
        tenant_id="tenant-bank-a",
        source_system="corebanking.adapter1",
        provisioned_by="test-operator",
    )
    assert record["validity_days"] == 45
    assert record["expires_at"]

    monkeypatch.setenv("FRAUDSHIELD_GATEWAY_CONNECTOR_TTL_DAYS", "forever")
    with pytest.raises(ValueError, match="must be an integer"):
        register_connector(
            store,
            connector_id="bank-a-invalid-lease",
            tenant_id="tenant-bank-a",
            source_system="corebanking.adapter1",
            provisioned_by="test-operator",
        )


def test_gateway_reservation_rechecks_connector_expiry_with_subsecond_precision(
    gateway_setup, monkeypatch
):
    store, _, _, _ = gateway_setup
    expiry = datetime(2026, 11, 8, 10, 15, 20, 500_000, tzinfo=timezone.utc)
    clock = [datetime(2026, 11, 8, 10, 15, 20, 400_000, tzinfo=timezone.utc)]
    monkeypatch.setattr("app.gateway.utc_now", lambda: clock[0])

    connection = store.connect()
    try:
        connection.execute(
            """
            UPDATE enterprise_gateway_connector_security
            SET expires_at=?
            WHERE connector_id=?
            """,
            (expiry.isoformat(), "bank-a-core"),
        )
        connection.commit()
    finally:
        connection.close()

    # Initial authentication succeeds 100 ms before lease expiry.
    assert get_active_connector(store, "bank-a-core") is not None

    # The signed request reaches atomic nonce reservation 200 ms after expiry,
    # still within the same integer epoch second. The second check must reject it.
    clock[0] = datetime(2026, 11, 8, 10, 15, 20, 700_000, tzinfo=timezone.utc)
    with pytest.raises(ConnectorInactive):
        reserve_gateway_request(
            store,
            connector_id="bank-a-core",
            nonce=secrets.token_urlsafe(24),
            timestamp=int(clock[0].timestamp()),
            body=event_body(),
        )

    connection = store.connect()
    try:
        nonce_count = connection.execute(
            "SELECT COUNT(*) FROM enterprise_gateway_nonces WHERE connector_id=?",
            ("bank-a-core",),
        ).fetchone()[0]
    finally:
        connection.close()
    assert nonce_count == 0


def test_gateway_and_benchmark_default_to_186ms_application_target():
    from app.integration_api import GATEWAY_SCREENING_DEADLINE_MS
    from fraudshield_sdk.benchmark import _parser

    assert GATEWAY_SCREENING_DEADLINE_MS == 186
    assert _parser().parse_args([]).target_ms == 186
    assert _parser().parse_args([]).batch_size == 10




def test_persistent_tenant_store_uses_wal_and_bounded_busy_timeout(tmp_path, monkeypatch):
    monkeypatch.delenv("FRAUDSHIELD_SQLITE_BUSY_TIMEOUT_MS", raising=False)
    store = TenantDataStore(tmp_path / "wal-store.db")
    store.initialize()
    connection = store.connect()
    try:
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
        busy_timeout = connection.execute("PRAGMA busy_timeout").fetchone()[0]
    finally:
        connection.close()

    assert str(journal_mode).lower() == "wal"
    assert busy_timeout == 150


def _mark_test_bank_as_sandbox(store):
    ensure_onboarding_schema(store)
    ensure_network_outbox(store)
    now = datetime.now(timezone.utc).isoformat()
    connection = store.connect()
    try:
        connection.execute(
            """
            INSERT INTO enterprise_bank_profiles(
                tenant_id, legal_name, country_code, licence_reference,
                core_banking_platform, onboarding_status, created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, 'sandbox', ?, ?)
            """,
            (
                "tenant-bank-a", "Synthetic Bank A Limited", "UGA",
                "UG-SYNTHETIC-001", "Synthetic Core Adapter", now, now,
            ),
        )
        connection.commit()
    finally:
        connection.close()


def _make_batch_body(events):
    return json.dumps(
        {"events": events}, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")


def test_bank_batch_gateway_commits_atomically_and_retries_idempotently(gateway_setup):
    store, client, secret, _ = gateway_setup
    _mark_test_bank_as_sandbox(store)
    first = json.loads(event_body())
    second = json.loads(event_body())
    first["subject_ref"] = "opaque-customer-ref-001"
    second["subject_ref"] = "opaque-customer-ref-002"
    body = _make_batch_body([first, second])
    batch_path = "/api/v1/gateway/bank-a-core/events/batch"

    response = client.post(
        batch_path, content=body,
        headers=signed_headers(secret, body, path=batch_path),
    )
    assert response.status_code == 202
    result = response.json()
    assert result["status"] == "accepted"
    assert result["batch_size"] == 2
    assert result["accepted_count"] == 2
    assert result["duplicate_count"] == 0
    assert all(item["status"] == "accepted" for item in result["results"])
    assert result["network_analysis_status"] == "deferred_background"

    retry = client.post(
        batch_path, content=body,
        headers=signed_headers(secret, body, path=batch_path),
    )
    assert retry.status_code == 200
    assert retry.json()["status"] == "duplicate"
    assert retry.json()["accepted_count"] == 0
    assert retry.json()["duplicate_count"] == 2

    connection = store.connect()
    try:
        event_count = connection.execute(
            "SELECT COUNT(*) FROM enterprise_events WHERE tenant_id=?",
            ("tenant-bank-a",),
        ).fetchone()[0]
        outbox_count = connection.execute(
            "SELECT COUNT(*) FROM enterprise_network_outbox WHERE tenant_id=?",
            ("tenant-bank-a",),
        ).fetchone()[0]
    finally:
        connection.close()
    assert event_count == 2
    assert outbox_count == 2


def test_bank_batch_payload_conflict_rolls_back_every_new_event(gateway_setup):
    store, client, secret, _ = gateway_setup
    _mark_test_bank_as_sandbox(store)
    existing = json.loads(event_body())
    original_body = _make_batch_body([existing])
    batch_path = "/api/v1/gateway/bank-a-core/events/batch"
    accepted = client.post(
        batch_path, content=original_body,
        headers=signed_headers(secret, original_body, path=batch_path),
    )
    assert accepted.status_code == 202

    new_event = json.loads(event_body())
    changed_existing = dict(existing)
    changed_existing["attributes"] = dict(existing["attributes"])
    changed_existing["attributes"]["amount_minor"] += 1000
    conflict_body = _make_batch_body([new_event, changed_existing])
    conflict = client.post(
        batch_path, content=conflict_body,
        headers=signed_headers(secret, conflict_body, path=batch_path),
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "EVENT_ID_CONFLICT"

    stored_new = store.get_event("tenant-bank-a", new_event["event_id"])
    assert stored_new is None


def test_batch_gateway_rejects_duplicate_ids_before_reserving_nonce(gateway_setup):
    store, client, secret, _ = gateway_setup
    _mark_test_bank_as_sandbox(store)
    item = json.loads(event_body())
    body = _make_batch_body([item, item])
    batch_path = "/api/v1/gateway/bank-a-core/events/batch"
    response = client.post(
        batch_path, content=body,
        headers=signed_headers(secret, body, path=batch_path),
    )
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "DUPLICATE_EVENT_ID_IN_BATCH"
    connection = store.connect()
    try:
        nonce_count = connection.execute(
            "SELECT COUNT(*) FROM enterprise_gateway_nonces WHERE connector_id=?",
            ("bank-a-core",),
        ).fetchone()[0]
    finally:
        connection.close()
    assert nonce_count == 0


def test_synthetic_onboarded_gateway_batch_p95_meets_186ms_target(gateway_setup):
    store, client, secret, _ = gateway_setup
    _mark_test_bank_as_sandbox(store)

    total_events = 80
    batch_size = 10
    batch_count = total_events // batch_size
    concurrency = 2
    batch_path = "/api/v1/gateway/bank-a-core/events/batch"

    def submit(_index):
        items = [json.loads(event_body()) for _ in range(batch_size)]
        body = _make_batch_body(items)
        started = time.perf_counter()
        response = client.post(
            batch_path, content=body,
            headers=signed_headers(secret, body, path=batch_path),
        )
        client_round_trip_ms = (time.perf_counter() - started) * 1000
        return response, client_round_trip_ms

    started = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        results = list(pool.map(submit, range(batch_count)))
    elapsed_seconds = time.perf_counter() - started

    failures = [
        (response.status_code, response.text[:300])
        for response, _ in results
        if response.status_code != 202
    ]
    assert not failures, f"Synthetic batch gateway load returned failures: {failures[:5]}"
    for response, _ in results:
        payload = response.json()
        assert payload["batch_size"] == batch_size
        assert payload["accepted_count"] == batch_size
        assert payload["network_analysis_status"] == "deferred_background"

    server_ms = sorted(
        float(response.headers["X-FraudShield-Processing-Ms"])
        for response, _ in results
    )
    client_ms = sorted(round_trip for _, round_trip in results)

    def percentile(values, percentile_value):
        index = max(0, math.ceil(len(values) * percentile_value / 100) - 1)
        return values[index]

    server_p50 = percentile(server_ms, 50)
    server_p95 = percentile(server_ms, 95)
    server_p99 = percentile(server_ms, 99)
    client_p95 = percentile(client_ms, 95)
    throughput_events = total_events / elapsed_seconds

    print(
        "SYNTHETIC_GATEWAY_BATCH_LOAD "
        f"events={total_events} batches={batch_count} batch_size={batch_size} "
        f"concurrency={concurrency} events_per_second={throughput_events:.2f} "
        f"server_p50_ms={server_p50:.3f} "
        f"server_p95_ms={server_p95:.3f} "
        f"server_p99_ms={server_p99:.3f} "
        f"client_p95_ms={client_p95:.3f}"
    )

    assert server_p95 <= 186, f"Batch server p95 {server_p95:.3f} ms exceeded 186 ms"
    assert server_p99 <= 200, f"Batch server p99 {server_p99:.3f} ms exceeded 200 ms"

    connection = store.connect()
    try:
        queued = connection.execute(
            """
            SELECT COUNT(*) FROM enterprise_network_outbox
            WHERE tenant_id=?
            """,
            ("tenant-bank-a",),
        ).fetchone()[0]
    finally:
        connection.close()
    assert queued == total_events
