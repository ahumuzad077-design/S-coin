from __future__ import annotations

from datetime import datetime, timezone

import secrets

import pytest
from fastapi.testclient import TestClient

from app.core.tenancy import Role
from app.core.tenant_store import TenantDataStore
from app.main import app
from app.tenant_api import get_store
from app.gateway import (
    gateway_secret_fingerprint,
    register_connector,
    revoke_connector,
    secret_environment_name,
    next_secret_environment_name,
)


@pytest.fixture
def connector_request_setup(tmp_path):
    store = TenantDataStore(tmp_path / "connector-requests.db")
    store.initialize()
    store.create_tenant("fraudshield-platform", "Fraud Shield Platform")
    store.create_tenant("bank-alpha", "Alpha Commercial Bank")
    store.create_tenant("bank-bravo", "Bravo Commercial Bank")

    platform_key = store.issue_credential(
        tenant_id="fraudshield-platform",
        actor_id="platform-operator",
        role=Role.PLATFORM_ADMIN,
        label="platform test key",
    )
    alpha_admin_key = store.issue_credential(
        tenant_id="bank-alpha",
        actor_id="alpha-admin",
        role=Role.TENANT_ADMIN,
        label="Alpha tenant admin",
    )
    bravo_admin_key = store.issue_credential(
        tenant_id="bank-bravo",
        actor_id="bravo-admin",
        role=Role.TENANT_ADMIN,
        label="Bravo tenant admin",
    )
    alpha_analyst_key = store.issue_credential(
        tenant_id="bank-alpha",
        actor_id="alpha-analyst",
        role=Role.ANALYST,
        label="Alpha analyst",
    )

    app.dependency_overrides[get_store] = lambda: store
    try:
        yield {
            "client": TestClient(app),
            "store": store,
            "platform": {"Authorization": f"Bearer {platform_key}"},
            "alpha": {"Authorization": f"Bearer {alpha_admin_key}"},
            "bravo": {"Authorization": f"Bearer {bravo_admin_key}"},
            "analyst": {"Authorization": f"Bearer {alpha_analyst_key}"},
        }
    finally:
        app.dependency_overrides.pop(get_store, None)


def _request_payload(connector_id: str = "alpha-core-primary") -> dict:
    return {
        "connector_id": connector_id,
        "label": "Alpha primary core adapter",
        "source_system": "corebanking.adapter1",
        "allowed_event_types": ["banking.transaction", "banking.account_activity"],
    }


def test_bank_admin_can_request_and_track_connector_with_tenant_isolation(
    connector_request_setup,
):
    client = connector_request_setup["client"]
    alpha_headers = connector_request_setup["alpha"]
    bravo_headers = connector_request_setup["bravo"]

    submitted = client.post(
        "/api/v1/bank/gateway-connector-requests",
        headers=alpha_headers,
        json=_request_payload(),
    )
    assert submitted.status_code == 201
    response = submitted.json()
    assert response["status"] == "requested"
    assert response["request_id"]
    assert "No connector or HMAC secret has been created" in response["message"]

    alpha_items = client.get(
        "/api/v1/bank/gateway-connector-requests", headers=alpha_headers
    )
    assert alpha_items.status_code == 200
    assert alpha_items.json()["count"] == 1
    assert alpha_items.json()["items"][0]["connector_id"] == "alpha-core-primary"

    bravo_items = client.get(
        "/api/v1/bank/gateway-connector-requests", headers=bravo_headers
    )
    assert bravo_items.status_code == 200
    assert bravo_items.json()["count"] == 0


def test_only_platform_admin_can_approve_and_approval_does_not_provision_connector(
    connector_request_setup,
):
    client = connector_request_setup["client"]
    store = connector_request_setup["store"]
    alpha_headers = connector_request_setup["alpha"]
    platform_headers = connector_request_setup["platform"]

    submitted = client.post(
        "/api/v1/bank/gateway-connector-requests",
        headers=alpha_headers,
        json=_request_payload(),
    )
    request_id = submitted.json()["request_id"]

    bank_cannot_list_global_queue = client.get(
        "/api/v1/platform/gateway-connector-requests", headers=alpha_headers
    )
    assert bank_cannot_list_global_queue.status_code == 403

    approved = client.post(
        f"/api/v1/platform/gateway-connector-requests/{request_id}/decision",
        headers=platform_headers,
        json={
            "decision": "approve",
            "review_note": "Approved for controlled sandbox provisioning.",
        },
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved_pending_provisioning"
    assert "can now provision the connector" in approved.json()["message"]

    tracked = client.get(
        "/api/v1/bank/gateway-connector-requests", headers=alpha_headers
    )
    assert tracked.json()["items"][0]["status"] == "approved_pending_provisioning"

    connection = store.connect()
    try:
        registered = connection.execute(
            "SELECT COUNT(*) FROM enterprise_integration_connectors WHERE connector_id=?",
            ("alpha-core-primary",),
        ).fetchone()[0]
        audit = connection.execute(
            """
            SELECT action FROM enterprise_tenant_audit
            WHERE tenant_id=? AND action LIKE 'GATEWAY_CONNECTOR_REQUEST_%'
            ORDER BY audit_id
            """,
            ("bank-alpha",),
        ).fetchall()
    finally:
        connection.close()

    assert registered == 0
    assert [row["action"] for row in audit] == [
        "GATEWAY_CONNECTOR_REQUESTED",
        "GATEWAY_CONNECTOR_REQUEST_APPROVED",
    ]


def test_analyst_cannot_request_connector_and_bank_cannot_submit_secret(
    connector_request_setup,
):
    client = connector_request_setup["client"]
    analyst_headers = connector_request_setup["analyst"]
    alpha_headers = connector_request_setup["alpha"]

    denied = client.post(
        "/api/v1/bank/gateway-connector-requests",
        headers=analyst_headers,
        json=_request_payload(),
    )
    assert denied.status_code == 403

    secret_attempt = client.post(
        "/api/v1/bank/gateway-connector-requests",
        headers=alpha_headers,
        json={**_request_payload(), "hmac_secret": "never-accept-this"},
    )
    assert secret_attempt.status_code == 422


def test_connector_request_validation_and_global_id_uniqueness(
    connector_request_setup,
):
    client = connector_request_setup["client"]
    alpha_headers = connector_request_setup["alpha"]
    bravo_headers = connector_request_setup["bravo"]

    invalid_event = client.post(
        "/api/v1/bank/gateway-connector-requests",
        headers=alpha_headers,
        json={
            **_request_payload(),
            "allowed_event_types": ["banking.transaction", "customer.password"],
        },
    )
    assert invalid_event.status_code == 422

    invalid_id = client.post(
        "/api/v1/bank/gateway-connector-requests",
        headers=alpha_headers,
        json=_request_payload("Alpha-Core-Primary"),
    )
    assert invalid_id.status_code == 422

    first = client.post(
        "/api/v1/bank/gateway-connector-requests",
        headers=alpha_headers,
        json=_request_payload(),
    )
    assert first.status_code == 201

    duplicate = client.post(
        "/api/v1/bank/gateway-connector-requests",
        headers=bravo_headers,
        json=_request_payload(),
    )
    assert duplicate.status_code == 409


def test_platform_can_reject_request_and_cannot_review_it_twice(
    connector_request_setup,
):
    client = connector_request_setup["client"]
    alpha_headers = connector_request_setup["alpha"]
    platform_headers = connector_request_setup["platform"]

    submitted = client.post(
        "/api/v1/bank/gateway-connector-requests",
        headers=alpha_headers,
        json=_request_payload(),
    )
    request_id = submitted.json()["request_id"]

    rejected = client.post(
        f"/api/v1/platform/gateway-connector-requests/{request_id}/decision",
        headers=platform_headers,
        json={"decision": "reject", "review_note": "Source-system details require clarification."},
    )
    assert rejected.status_code == 200
    assert rejected.json()["status"] == "rejected"

    repeated = client.post(
        f"/api/v1/platform/gateway-connector-requests/{request_id}/decision",
        headers=platform_headers,
        json={"decision": "approve"},
    )
    assert repeated.status_code == 409

    filtered = client.get(
        "/api/v1/platform/gateway-connector-requests?status=rejected",
        headers=platform_headers,
    )
    assert filtered.status_code == 200
    assert filtered.json()["count"] == 1
    assert filtered.json()["items"][0]["review_note"] == "Source-system details require clarification."


def test_bank_admin_can_check_own_gateway_runtime_secret_preflight_without_creating_event(
    connector_request_setup, monkeypatch
):
    store = connector_request_setup["store"]
    client = connector_request_setup["client"]
    alpha_headers = connector_request_setup["alpha"]
    bravo_headers = connector_request_setup["bravo"]

    register_connector(
        store,
        connector_id="alpha-core-primary",
        tenant_id="bank-alpha",
        source_system="corebanking.adapter1",
        provisioned_by="platform-operator",
    )
    register_connector(
        store,
        connector_id="bravo-core-primary",
        tenant_id="bank-bravo",
        source_system="corebanking.adapter2",
        provisioned_by="platform-operator",
    )

    listed = client.get("/api/v1/bank/gateway-connectors", headers=alpha_headers)
    assert listed.status_code == 200
    assert listed.json()["count"] == 1
    connector = listed.json()["items"][0]
    assert connector["connector_id"] == "alpha-core-primary"
    assert connector["readiness_status"] == "awaiting_runtime_secret"
    assert connector["server_secret_configured"] is False
    assert "hmac_secret" not in connector
    assert "api_key" not in connector

    not_ready = client.get(
        "/api/v1/bank/gateway-connectors/alpha-core-primary/preflight",
        headers=alpha_headers,
    )
    assert not_ready.status_code == 200
    assert not_ready.json()["ready"] is False
    assert not_ready.json()["status"] == "awaiting_runtime_secret"
    assert not_ready.json()["preflight_only"] is True
    assert not_ready.json()["transaction_created"] is False

    monkeypatch.setenv(
        secret_environment_name("alpha-core-primary"),
        "S" * 48,
    )
    ready = client.get(
        "/api/v1/bank/gateway-connectors/alpha-core-primary/preflight",
        headers=alpha_headers,
    )
    assert ready.status_code == 200
    assert ready.json()["ready"] is True
    assert ready.json()["tenant_binding_verified"] is True
    assert ready.json()["server_secret_configured"] is True
    assert ready.json()["first_signed_event_received"] is False
    assert ready.json()["gateway_endpoint"] == (
        "/api/v1/gateway/alpha-core-primary/events"
    )
    assert ready.json()["transaction_created"] is False
    assert "S" * 48 not in ready.text
    assert ready.headers["cache-control"] == "no-store"

    # A preflight is read-only: it must not create a transaction or event row.
    connection = store.connect()
    try:
        event_count = connection.execute(
            "SELECT COUNT(*) FROM enterprise_events WHERE tenant_id=?",
            ("bank-alpha",),
        ).fetchone()[0]
    finally:
        connection.close()
    assert event_count == 0

    # The tenant-scoped bank APIs must not disclose another bank's connector.
    cross_tenant = client.get(
        "/api/v1/bank/gateway-connectors/bravo-core-primary/preflight",
        headers=alpha_headers,
    )
    assert cross_tenant.status_code == 404

    alpha_only = client.get(
        "/api/v1/bank/gateway-connectors",
        headers=alpha_headers,
    )
    assert [item["connector_id"] for item in alpha_only.json()["items"]] == [
        "alpha-core-primary"
    ]


def test_only_bank_tenant_admin_can_use_gateway_readiness_endpoints(
    connector_request_setup,
):
    client = connector_request_setup["client"]
    analyst_headers = connector_request_setup["analyst"]
    denied_list = client.get(
        "/api/v1/bank/gateway-connectors", headers=analyst_headers
    )
    assert denied_list.status_code == 403
    denied_preflight = client.get(
        "/api/v1/bank/gateway-connectors/alpha-core-primary/preflight",
        headers=analyst_headers,
    )
    assert denied_preflight.status_code == 403


def test_revoked_gateway_connector_fails_readiness_preflight(
    connector_request_setup,
):
    store = connector_request_setup["store"]
    client = connector_request_setup["client"]
    alpha_headers = connector_request_setup["alpha"]
    register_connector(
        store,
        connector_id="alpha-core-revoked",
        tenant_id="bank-alpha",
        source_system="corebanking.adapter1",
        provisioned_by="platform-operator",
    )
    revoked = revoke_connector(
        store,
        tenant_id="bank-alpha",
        connector_id="alpha-core-revoked",
        actor_id="platform-operator",
    )
    assert revoked is True

    result = client.get(
        "/api/v1/bank/gateway-connectors/alpha-core-revoked/preflight",
        headers=alpha_headers,
    )
    assert result.status_code == 200
    assert result.json()["ready"] is False
    assert result.json()["status"] == "revoked"
    assert result.json()["transaction_created"] is False


def test_platform_can_inspect_and_renew_expired_connector_with_audit(
    connector_request_setup, monkeypatch
):
    store = connector_request_setup["store"]
    client = connector_request_setup["client"]
    platform_headers = connector_request_setup["platform"]
    alpha_headers = connector_request_setup["alpha"]

    record = register_connector(
        store,
        connector_id="alpha-core-expiring",
        tenant_id="bank-alpha",
        source_system="corebanking.adapter1",
        provisioned_by="platform-operator",
        validity_days=90,
    )
    assert record["validity_days"] == 90
    assert record["expires_at"]

    connection = store.connect()
    try:
        connection.execute(
            """
            UPDATE enterprise_gateway_connector_security
            SET expires_at='2026-11-07T00:00:00+00:00'
            WHERE connector_id=?
            """,
            ("alpha-core-expiring",),
        )
        connection.commit()
    finally:
        connection.close()

    # The bank can see expiry but cannot see the cross-bank inventory.
    bank_view = client.get(
        "/api/v1/bank/gateway-connectors", headers=alpha_headers
    )
    item = next(
        item for item in bank_view.json()["items"]
        if item["connector_id"] == "alpha-core-expiring"
    )
    assert item["status"] == "expired"
    assert item["readiness_status"] == "expired"
    assert item["server_secret_configured"] is False

    denied = client.get(
        "/api/v1/platform/gateway-connectors", headers=alpha_headers
    )
    assert denied.status_code == 403

    inventory = client.get(
        "/api/v1/platform/gateway-connectors", headers=platform_headers
    )
    assert inventory.status_code == 200
    platform_item = next(
        item for item in inventory.json()["items"]
        if item["connector_id"] == "alpha-core-expiring"
    )
    assert platform_item["tenant_display_name"] == "Alpha Commercial Bank"
    assert platform_item["status"] == "expired"
    assert platform_item["expires_at"] == "2026-11-07T00:00:00+00:00"
    assert inventory.headers["cache-control"] == "no-store"

    bank_cannot_renew = client.post(
        "/api/v1/platform/gateway-connectors/alpha-core-expiring/renew",
        headers=alpha_headers,
        json={"validity_days": 30},
    )
    assert bank_cannot_renew.status_code == 403

    renewed = client.post(
        "/api/v1/platform/gateway-connectors/alpha-core-expiring/renew",
        headers=platform_headers,
        json={
            "validity_days": 30,
            "review_note": "Sandbox connectivity and bank authorization rechecked.",
        },
    )
    assert renewed.status_code == 200, renewed.text
    result = renewed.json()
    assert result["status"] == "active"
    assert result["validity_days"] == 30
    assert result["expires_at"] > datetime.now(timezone.utc).isoformat()
    assert "HMAC secret values were not changed or returned" in result["message"]

    monkeypatch.setenv(
        secret_environment_name("alpha-core-expiring"),
        "R" * 48,
    )
    preflight = client.get(
        "/api/v1/bank/gateway-connectors/alpha-core-expiring/preflight",
        headers=alpha_headers,
    )
    assert preflight.status_code == 200
    assert preflight.json()["ready"] is True
    assert preflight.json()["status"] == "ready_for_signed_sandbox_traffic"
    assert preflight.json()["expires_at"] == result["expires_at"]

    connection = store.connect()
    try:
        audit = connection.execute(
            """
            SELECT actor_id, action, details_json
            FROM enterprise_tenant_audit
            WHERE tenant_id=? AND action='GATEWAY_CONNECTOR_RENEWED'
            ORDER BY audit_id DESC LIMIT 1
            """,
            ("bank-alpha",),
        ).fetchone()
    finally:
        connection.close()
    assert audit is not None
    assert audit["actor_id"] == "platform-operator"
    assert audit["action"] == "GATEWAY_CONNECTOR_RENEWED"
    assert "rechecked" in audit["details_json"]


def test_revoked_connector_cannot_be_renewed(connector_request_setup):
    store = connector_request_setup["store"]
    client = connector_request_setup["client"]
    platform_headers = connector_request_setup["platform"]

    register_connector(
        store,
        connector_id="alpha-core-revoked-renewal",
        tenant_id="bank-alpha",
        source_system="corebanking.adapter1",
        provisioned_by="platform-operator",
    )
    assert revoke_connector(
        store,
        tenant_id="bank-alpha",
        connector_id="alpha-core-revoked-renewal",
        actor_id="platform-operator",
    )

    response = client.post(
        "/api/v1/platform/gateway-connectors/alpha-core-revoked-renewal/renew",
        headers=platform_headers,
        json={"validity_days": 90},
    )
    assert response.status_code == 409


def test_approved_connector_can_be_provisioned_once_only_by_platform_admin(
    connector_request_setup, monkeypatch
):
    client = connector_request_setup["client"]
    store = connector_request_setup["store"]
    alpha_headers = connector_request_setup["alpha"]
    platform_headers = connector_request_setup["platform"]

    submitted = client.post(
        "/api/v1/bank/gateway-connector-requests",
        headers=alpha_headers,
        json=_request_payload(),
    )
    request_id = submitted.json()["request_id"]
    provision_path = (
        f"/api/v1/platform/gateway-connector-requests/{request_id}/provision"
    )

    # A bank cannot provision its own connector or receive the platform secret.
    bank_denied = client.post(provision_path, headers=alpha_headers, json={})
    assert bank_denied.status_code == 403

    # Requests must pass platform review before any connector is registered.
    unapproved = client.post(provision_path, headers=platform_headers, json={})
    assert unapproved.status_code == 409
    assert "Only an approved" in unapproved.json()["detail"]

    approved = client.post(
        f"/api/v1/platform/gateway-connector-requests/{request_id}/decision",
        headers=platform_headers,
        json={
            "decision": "approve",
            "review_note": "Approved for controlled sandbox integration.",
        },
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved_pending_provisioning"

    provisioned = client.post(provision_path, headers=platform_headers, json={})
    assert provisioned.status_code == 201, provisioned.text
    result = provisioned.json()
    assert result["request_id"] == request_id
    assert result["tenant_id"] == "bank-alpha"
    assert result["connector_id"] == "alpha-core-primary"
    assert result["status"] == "active"
    assert result["shown_once"] is True
    assert result["secret_storage"] == "not_stored_in_application_database"
    assert result["hmac_secret"]
    assert len(result["hmac_secret"].encode("utf-8")) >= 32
    assert result["secret_environment_variable"] == secret_environment_name(
        "alpha-core-primary"
    )
    assert provisioned.headers["cache-control"] == "no-store"
    assert provisioned.headers["pragma"] == "no-cache"
    assert provisioned.headers["referrer-policy"] == "no-referrer"

    # The connector is tenant-bound, but its secret is not persisted in the DB.
    connection = store.connect()
    try:
        connector = connection.execute(
            """
            SELECT tenant_id, source_system, allowed_event_types_json, status
            FROM enterprise_integration_connectors WHERE connector_id=?
            """,
            ("alpha-core-primary",),
        ).fetchone()
        audit = connection.execute(
            """
            SELECT actor_id, action, details_json
            FROM enterprise_tenant_audit
            WHERE tenant_id=? AND entity_ref=?
              AND action='GATEWAY_CONNECTOR_PROVISIONED'
            ORDER BY audit_id DESC LIMIT 1
            """,
            ("bank-alpha", "alpha-core-primary"),
        ).fetchone()
        key_issue_audit = connection.execute(
            """
            SELECT actor_id, action, details_json
            FROM enterprise_tenant_audit
            WHERE tenant_id=? AND entity_ref=? AND action='GATEWAY_SECRET_ISSUED'
            ORDER BY audit_id DESC LIMIT 1
            """,
            ("bank-alpha", "alpha-core-primary"),
        ).fetchone()
        connector_record = str(dict(connector))
        audit_record = str(dict(audit))
    finally:
        connection.close()

    assert connector["tenant_id"] == "bank-alpha"
    assert connector["source_system"] == "corebanking.adapter1"
    assert connector["status"] == "active"
    assert "banking.transaction" in connector["allowed_event_types_json"]
    assert result["hmac_secret"] not in connector_record
    assert result["hmac_secret"] not in audit_record
    assert audit["actor_id"] == "platform-operator"
    assert audit["action"] == "GATEWAY_CONNECTOR_PROVISIONED"
    assert request_id in audit["details_json"]
    assert key_issue_audit is not None
    assert key_issue_audit["actor_id"] == "platform-operator"
    assert key_issue_audit["action"] == "GATEWAY_SECRET_ISSUED"
    assert result["hmac_secret"] not in key_issue_audit["details_json"]
    assert "fingerprint_prefix" in key_issue_audit["details_json"]

    # Bank users only see provisioning state and safe metadata, never the secret.
    bank_requests = client.get(
        "/api/v1/bank/gateway-connector-requests",
        headers=alpha_headers,
    )
    assert bank_requests.status_code == 200
    bank_item = bank_requests.json()["items"][0]
    assert bank_item["provisioning_status"] == "provisioned"
    assert result["hmac_secret"] not in bank_requests.text
    assert "hmac_secret" not in bank_requests.text

    # Runtime readiness remains false until operations installs the returned
    # secret into the matching runtime secret-manager variable.
    not_ready = client.get(
        "/api/v1/bank/gateway-connectors/alpha-core-primary/preflight",
        headers=alpha_headers,
    )
    assert not_ready.status_code == 200
    assert not_ready.json()["ready"] is False
    assert not_ready.json()["status"] == "awaiting_runtime_secret"
    assert result["hmac_secret"] not in not_ready.text

    monkeypatch.setenv(
        result["secret_environment_variable"], result["hmac_secret"]
    )
    ready = client.get(
        "/api/v1/bank/gateway-connectors/alpha-core-primary/preflight",
        headers=alpha_headers,
    )
    assert ready.status_code == 200
    assert ready.json()["ready"] is True
    assert ready.json()["server_secret_configured"] is True
    assert result["hmac_secret"] not in ready.text

    # The full secret cannot be fetched again by repeating the provision call.
    repeated = client.post(provision_path, headers=platform_headers, json={})
    assert repeated.status_code == 409
    assert "cannot be retrieved again" in repeated.json()["detail"]
    assert result["hmac_secret"] not in repeated.text


def test_bank_and_platform_views_show_effective_connector_lifecycle_and_revoke(
    connector_request_setup,
):
    client = connector_request_setup["client"]
    store = connector_request_setup["store"]
    alpha_headers = connector_request_setup["alpha"]
    platform_headers = connector_request_setup["platform"]
    connector_id = "alpha-core-lifecycle"

    submitted = client.post(
        "/api/v1/bank/gateway-connector-requests",
        headers=alpha_headers,
        json=_request_payload(connector_id),
    )
    assert submitted.status_code == 201
    request_id = submitted.json()["request_id"]

    approved = client.post(
        f"/api/v1/platform/gateway-connector-requests/{request_id}/decision",
        headers=platform_headers,
        json={
            "decision": "approve",
            "review_note": "Approved for sandbox lifecycle validation.",
        },
    )
    assert approved.status_code == 200

    provisioned = client.post(
        f"/api/v1/platform/gateway-connector-requests/{request_id}/provision",
        headers=platform_headers,
    )
    assert provisioned.status_code == 201, provisioned.text
    secret = provisioned.json()["hmac_secret"]

    # The bank request view reflects the actual registered connector state.
    bank_view = client.get(
        "/api/v1/bank/gateway-connector-requests",
        headers=alpha_headers,
    )
    assert bank_view.status_code == 200
    bank_item = next(
        item for item in bank_view.json()["items"]
        if item["connector_id"] == connector_id
    )
    assert bank_item["status"] == "provisioned"
    assert bank_item["request_status"] == "approved_pending_provisioning"
    assert bank_item["provisioned"] is True
    assert bank_item["expires_at"] == provisioned.json()["expires_at"]
    assert secret not in bank_view.text
    assert "hmac_secret" not in bank_view.text

    # No bank credential, including another bank's administrator, can revoke.
    denied = client.post(
        f"/api/v1/platform/gateway-connectors/{connector_id}/revoke",
        headers=alpha_headers,
        json={"review_note": "Testing platform-only control."},
    )
    assert denied.status_code == 403

    invalid_reason = client.post(
        f"/api/v1/platform/gateway-connectors/{connector_id}/revoke",
        headers=platform_headers,
        json={"review_note": "no"},
    )
    assert invalid_reason.status_code == 422
    # Invalid review reasons must not change connector state.
    still_active = client.get(
        "/api/v1/platform/gateway-connectors",
        headers=platform_headers,
    )
    assert next(
        item for item in still_active.json()["items"]
        if item["connector_id"] == connector_id
    )["registered_status"] == "active"

    revoked = client.post(
        f"/api/v1/platform/gateway-connectors/{connector_id}/revoke",
        headers=platform_headers,
        json={"review_note": "Adapter secret exposure exercise completed."},
    )
    assert revoked.status_code == 200, revoked.text
    assert revoked.json()["status"] == "revoked"
    assert revoked.headers["cache-control"] == "no-store"
    assert revoked.headers["pragma"] == "no-cache"
    assert secret not in revoked.text

    # Bank and platform inventories must now say revoked, not pending/provisioned.
    bank_after = client.get(
        "/api/v1/bank/gateway-connector-requests",
        headers=alpha_headers,
    )
    bank_item_after = next(
        item for item in bank_after.json()["items"]
        if item["connector_id"] == connector_id
    )
    assert bank_item_after["status"] == "revoked"
    assert bank_item_after["request_status"] == "approved_pending_provisioning"
    assert bank_item_after["provisioned"] is True
    assert secret not in bank_after.text

    bank_preflight = client.get(
        f"/api/v1/bank/gateway-connectors/{connector_id}/preflight",
        headers=alpha_headers,
    )
    assert bank_preflight.status_code == 200
    assert bank_preflight.json()["ready"] is False
    assert bank_preflight.json()["status"] == "revoked"
    assert bank_preflight.json()["transaction_created"] is False
    assert secret not in bank_preflight.text

    platform_inventory = client.get(
        "/api/v1/platform/gateway-connector-requests?status=revoked",
        headers=platform_headers,
    )
    assert platform_inventory.status_code == 200
    platform_item = next(
        item for item in platform_inventory.json()["items"]
        if item["connector_id"] == connector_id
    )
    assert platform_item["status"] == "revoked"
    assert platform_item["request_status"] == "approved_pending_provisioning"
    assert platform_item["provisioned"] is True

    # The revocation and cleanup instructions are committed in one audit record.
    connection = store.connect()
    try:
        audit = connection.execute(
            """
            SELECT actor_id, action, details_json
            FROM enterprise_tenant_audit
            WHERE tenant_id=? AND action='GATEWAY_CONNECTOR_REVOKED'
              AND entity_ref=?
            ORDER BY audit_id DESC LIMIT 1
            """,
            ("bank-alpha", connector_id),
        ).fetchone()
    finally:
        connection.close()
    assert audit is not None
    assert audit["actor_id"] == "platform-operator"
    assert audit["action"] == "GATEWAY_CONNECTOR_REVOKED"
    assert "Adapter secret exposure exercise completed." in audit["details_json"]
    assert secret_environment_name(connector_id) in audit["details_json"]
    assert next_secret_environment_name(connector_id) in audit["details_json"]
    assert secret not in audit["details_json"]

    repeated = client.post(
        f"/api/v1/platform/gateway-connectors/{connector_id}/revoke",
        headers=platform_headers,
        json={"review_note": "Repeated revocation test."},
    )
    assert repeated.status_code == 409


def test_effective_connector_expiry_is_reported_in_bank_and_platform_request_queues(
    connector_request_setup,
):
    client = connector_request_setup["client"]
    store = connector_request_setup["store"]
    alpha_headers = connector_request_setup["alpha"]
    platform_headers = connector_request_setup["platform"]
    connector_id = "alpha-core-expiry-view"

    submitted = client.post(
        "/api/v1/bank/gateway-connector-requests",
        headers=alpha_headers,
        json=_request_payload(connector_id),
    )
    request_id = submitted.json()["request_id"]
    approved = client.post(
        f"/api/v1/platform/gateway-connector-requests/{request_id}/decision",
        headers=platform_headers,
        json={"decision": "approve", "review_note": "Expiry view test approved."},
    )
    assert approved.status_code == 200
    provisioned = client.post(
        f"/api/v1/platform/gateway-connector-requests/{request_id}/provision",
        headers=platform_headers,
    )
    assert provisioned.status_code == 201

    connection = store.connect()
    try:
        connection.execute(
            """
            UPDATE enterprise_gateway_connector_security
            SET expires_at='2000-01-01T00:00:00+00:00'
            WHERE connector_id=? AND tenant_id=?
            """,
            (connector_id, "bank-alpha"),
        )
        connection.commit()
    finally:
        connection.close()

    bank_view = client.get(
        "/api/v1/bank/gateway-connector-requests",
        headers=alpha_headers,
    )
    bank_item = next(
        item for item in bank_view.json()["items"]
        if item["connector_id"] == connector_id
    )
    assert bank_item["status"] == "expired"
    assert bank_item["request_status"] == "approved_pending_provisioning"
    assert bank_item["provisioned"] is True

    platform_view = client.get(
        "/api/v1/platform/gateway-connector-requests?status=expired",
        headers=platform_headers,
    )
    assert platform_view.status_code == 200
    item = next(
        item for item in platform_view.json()["items"]
        if item["connector_id"] == connector_id
    )
    assert item["status"] == "expired"
    assert item["request_status"] == "approved_pending_provisioning"
    assert item["provisioned"] is True


def test_platform_hmac_rotation_is_one_time_versioned_and_verified_before_finalisation(
    connector_request_setup, monkeypatch
):
    client = connector_request_setup["client"]
    store = connector_request_setup["store"]
    alpha_headers = connector_request_setup["alpha"]
    bravo_headers = connector_request_setup["bravo"]
    platform_headers = connector_request_setup["platform"]
    connector_id = "alpha-core-key-rotation"
    primary_name = secret_environment_name(connector_id)
    next_name = next_secret_environment_name(connector_id)
    old_secret = secrets.token_urlsafe(48)

    register_connector(
        store,
        connector_id=connector_id,
        tenant_id="bank-alpha",
        source_system="corebanking.adapter1",
        provisioned_by="platform-operator",
        secret_fingerprint=gateway_secret_fingerprint(old_secret),
    )
    monkeypatch.setenv(primary_name, old_secret)
    monkeypatch.delenv(next_name, raising=False)

    request_path = f"/api/v1/platform/gateway-connectors/{connector_id}/rotate"
    payload = {
        "overlap_minutes": 60,
        "review_note": "Scheduled sandbox key rotation after bank adapter change approval.",
    }

    # Neither bank admin nor another bank tenant can issue a replacement key.
    assert client.post(request_path, headers=alpha_headers, json=payload).status_code == 403
    assert client.post(request_path, headers=bravo_headers, json=payload).status_code == 403

    issued = client.post(request_path, headers=platform_headers, json=payload)
    assert issued.status_code == 201, issued.text
    result = issued.json()
    candidate = result["hmac_secret"]
    assert result["status"] == "rotation_pending"
    assert result["shown_once"] is True
    assert result["secret_storage"] == "sha256_fingerprint_only"
    assert result["active_key_version"] == 1
    assert result["candidate_key_version"] == 2
    assert result["secret_environment_variable"] == next_name
    assert len(candidate.encode("utf-8")) >= 32
    assert result["rotation_expires_at"]
    assert issued.headers["cache-control"] == "no-store"
    assert issued.headers["pragma"] == "no-cache"
    assert issued.headers["referrer-policy"] == "no-referrer"

    # Repeating the issuance call cannot mint a second candidate while one is pending.
    repeated = client.post(request_path, headers=platform_headers, json=payload)
    assert repeated.status_code == 409
    assert "already pending" in repeated.json()["detail"]
    assert candidate not in repeated.text

    # Candidate fingerprint is metadata only; raw secret is absent from storage and audit.
    connection = store.connect()
    try:
        security = connection.execute(
            """
            SELECT active_secret_version, active_secret_fingerprint,
                   next_secret_version, next_secret_fingerprint,
                   rotation_expires_at
            FROM enterprise_gateway_connector_security
            WHERE connector_id=?
            """,
            (connector_id,),
        ).fetchone()
        audit_rows = connection.execute(
            """
            SELECT action, details_json FROM enterprise_tenant_audit
            WHERE tenant_id=? AND entity_ref=? AND action IN (
                'GATEWAY_SECRET_ROTATION_PREPARED', 'GATEWAY_SECRET_TRACKED'
            )
            ORDER BY audit_id
            """,
            ("bank-alpha", connector_id),
        ).fetchall()
    finally:
        connection.close()
    assert security["active_secret_version"] == 1
    assert security["active_secret_fingerprint"] == gateway_secret_fingerprint(old_secret)
    assert security["next_secret_version"] == 2
    assert security["next_secret_fingerprint"] == gateway_secret_fingerprint(candidate)
    assert candidate not in str(dict(security))
    assert candidate not in str([dict(row) for row in audit_rows])
    assert any(row["action"] == "GATEWAY_SECRET_ROTATION_PREPARED" for row in audit_rows)

    # Once the candidate is staged in _NEXT, inventory shows the overlap without exposing fingerprints.
    monkeypatch.setenv(next_name, candidate)
    inventory = client.get(
        "/api/v1/platform/gateway-connectors", headers=platform_headers
    )
    assert inventory.status_code == 200
    item = next(
        item for item in inventory.json()["items"]
        if item["connector_id"] == connector_id
    )
    assert item["rotation_pending"] is True
    assert item["rotation_overlap_active"] is True
    assert item["next_secret_version"] == 2
    assert "active_secret_fingerprint" not in item
    assert "next_secret_fingerprint" not in item
    assert candidate not in inventory.text

    finalize_path = (
        f"/api/v1/platform/gateway-connectors/{connector_id}/rotation/finalize"
    )
    finalize_payload = {
        "bank_adapter_confirmed": True,
        "review_note": "Bank adapter passed signed sandbox event using candidate key version 2.",
    }

    # The platform cannot finalise while the runtime primary still contains the old key.
    not_promoted = client.post(
        finalize_path, headers=platform_headers, json=finalize_payload
    )
    assert not_promoted.status_code == 409
    assert "do not match" in not_promoted.json()["detail"]

    # Promotion is staged by placing the candidate in both slots; the gateway helper
    # then verifies its fingerprint against the recorded candidate before retiring v1.
    monkeypatch.setenv(primary_name, candidate)
    promoted = client.post(
        finalize_path, headers=platform_headers, json=finalize_payload
    )
    assert promoted.status_code == 200, promoted.text
    final_result = promoted.json()
    assert final_result["status"] == "active"
    assert final_result["active_key_version"] == 2
    assert final_result["rotation_pending"] is False
    assert final_result["runtime_cleanup_required"] is True
    assert final_result["secret_environment_variables_to_remove"] == [next_name]
    assert candidate not in promoted.text

    connection = store.connect()
    try:
        security_after = connection.execute(
            """
            SELECT active_secret_version, active_secret_fingerprint,
                   next_secret_version, next_secret_fingerprint,
                   last_secret_rotated_at
            FROM enterprise_gateway_connector_security
            WHERE connector_id=?
            """,
            (connector_id,),
        ).fetchone()
        final_audit = connection.execute(
            """
            SELECT actor_id, action, details_json
            FROM enterprise_tenant_audit
            WHERE tenant_id=? AND entity_ref=? AND action='GATEWAY_SECRET_ROTATED'
            ORDER BY audit_id DESC LIMIT 1
            """,
            ("bank-alpha", connector_id),
        ).fetchone()
    finally:
        connection.close()
    assert security_after["active_secret_version"] == 2
    assert security_after["active_secret_fingerprint"] == gateway_secret_fingerprint(candidate)
    assert security_after["next_secret_version"] is None
    assert security_after["next_secret_fingerprint"] is None
    assert security_after["last_secret_rotated_at"]
    assert final_audit["actor_id"] == "platform-operator"
    assert final_audit["action"] == "GATEWAY_SECRET_ROTATED"
    assert "Bank adapter passed signed sandbox event" in final_audit["details_json"]
    assert '"bank_adapter_confirmed": true' in final_audit["details_json"]
    assert candidate not in final_audit["details_json"]

    # The bank-facing inventory remains metadata-only and never returns key fingerprints or values.
    bank_inventory = client.get(
        "/api/v1/bank/gateway-connectors", headers=alpha_headers
    )
    assert bank_inventory.status_code == 200
    assert candidate not in bank_inventory.text
    assert "active_secret_fingerprint" not in bank_inventory.text
    assert "next_secret_fingerprint" not in bank_inventory.text
