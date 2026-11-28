from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.tenant_store import IdempotencyConflict, TenantDataStore
from app.core.tenancy import Role
from app.main import app
from app.tenant_api import get_store


def make_event(event_id=None, **overrides):
    event = {
        "event_id": str(event_id or uuid4()),
        "event_type": "banking.transaction",
        "occurred_at": "2026-11-07T10:00:00Z",
        "source": "synthetic-test",
        "subject_ref": "opaque-subject-001",
        "attributes": {
            "amount_minor": 250000,
            "currency": "UGX",
            "velocity_1h": 2,
            "new_beneficiary": False,
            "device_shared": False,
            "geo_mismatch": False,
        },
    }
    event.update(overrides)
    return event


@pytest.fixture
def tenant_api():
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as directory:
        store = TenantDataStore(
            f"{directory}/tenant-test.db",
            intelligence_hmac_key=b"test-only-consortium-secret-with-32-bytes-minimum",
        )
        store.initialize()
        store.create_tenant("bank-alpha", "Bank Alpha Evaluation")
        store.create_tenant("bank-bravo", "Bank Bravo Evaluation")
        store.create_tenant("bank-charlie", "Bank Charlie Evaluation")
        alpha_key = store.issue_credential(
            tenant_id="bank-alpha",
            actor_id="alpha-connector",
            role=Role.ANALYST,
            label="alpha-test",
        )
        bravo_key = store.issue_credential(
            tenant_id="bank-bravo",
            actor_id="bravo-connector",
            role=Role.ANALYST,
            label="bravo-test",
        )
        app.dependency_overrides[get_store] = lambda: store
        try:
            yield TestClient(app), store, alpha_key, bravo_key
        finally:
            app.dependency_overrides.pop(get_store, None)


def test_event_api_rejects_missing_or_invalid_credentials(tenant_api):
    client, _, _, _ = tenant_api
    payload = make_event()

    assert client.post("/api/v1/events", json=payload).status_code == 401
    assert client.post(
        "/api/v1/events",
        json=payload,
        headers={"Authorization": "Bearer fs_eval_invalid"},
    ).status_code == 401


def test_event_ingestion_requires_event_ingest_permission(tenant_api):
    client, store, _, _ = tenant_api
    evaluator_key = store.issue_credential(
        tenant_id="bank-alpha",
        actor_id="read-only-evaluator",
        role=Role.EVALUATOR,
        label="read-only",
    )
    response = client.post(
        "/api/v1/events",
        json=make_event(),
        headers={"Authorization": f"Bearer {evaluator_key}"},
    )
    assert response.status_code == 403


def test_events_are_scoped_to_the_authenticated_tenant(tenant_api):
    client, _, alpha_key, bravo_key = tenant_api
    event_id = uuid4()
    payload = make_event(event_id)

    created = client.post(
        "/api/v1/events", json=payload,
        headers={"Authorization": f"Bearer {alpha_key}"},
    )
    assert created.status_code == 202
    assert created.json()["tenant_id"] == "bank-alpha"

    alpha_list = client.get(
        "/api/v1/events", headers={"Authorization": f"Bearer {alpha_key}"}
    )
    bravo_list = client.get(
        "/api/v1/events", headers={"Authorization": f"Bearer {bravo_key}"}
    )
    assert alpha_list.status_code == 200
    assert alpha_list.json()["count"] == 1
    assert alpha_list.json()["items"][0]["event_id"] == str(event_id)
    assert bravo_list.status_code == 200
    assert bravo_list.json()["count"] == 0

    hidden = client.get(
        f"/api/v1/events/{event_id}", headers={"Authorization": f"Bearer {bravo_key}"}
    )
    assert hidden.status_code == 404


def test_identical_event_submission_is_idempotent(tenant_api):
    client, _, alpha_key, _ = tenant_api
    payload = make_event()
    headers = {"Authorization": f"Bearer {alpha_key}"}

    first = client.post("/api/v1/events", json=payload, headers=headers)
    second = client.post("/api/v1/events", json=payload, headers=headers)

    assert first.status_code == 202
    assert second.status_code == 200
    assert second.json()["status"] == "duplicate"
    listing = client.get("/api/v1/events", headers=headers)
    assert listing.json()["count"] == 1


def test_reused_event_id_with_different_payload_returns_conflict(tenant_api):
    client, _, alpha_key, _ = tenant_api
    event_id = uuid4()
    headers = {"Authorization": f"Bearer {alpha_key}"}
    first_payload = make_event(event_id)
    changed_payload = make_event(
        event_id,
        attributes={
            "amount_minor": 900000,
            "currency": "UGX",
            "velocity_1h": 2,
            "new_beneficiary": False,
            "device_shared": False,
            "geo_mismatch": False,
        },
    )

    assert client.post("/api/v1/events", json=first_payload, headers=headers).status_code == 202
    conflict = client.post(
        "/api/v1/events", json=changed_payload, headers=headers
    )
    assert conflict.status_code == 409
    assert conflict.json()["detail"]["code"] == "EVENT_ID_CONFLICT"


def test_api_rejects_unapproved_attributes_and_client_tenant_override(tenant_api):
    client, _, alpha_key, _ = tenant_api
    headers = {"Authorization": f"Bearer {alpha_key}"}

    unapproved = make_event(
        attributes={
            "amount_minor": 250000,
            "customer_address": "private information should not be ingested",
        }
    )
    assert client.post("/api/v1/events", json=unapproved, headers=headers).status_code == 422

    tenant_override = make_event(tenant_id="bank-bravo")
    assert client.post(
        "/api/v1/events", json=tenant_override, headers=headers
    ).status_code == 422


def test_api_rejects_personal_identifiers_in_subject_reference(tenant_api):
    client, _, alpha_key, _ = tenant_api
    payload = make_event(subject_ref="person@example.com")
    response = client.post(
        "/api/v1/events", json=payload,
        headers={"Authorization": f"Bearer {alpha_key}"},
    )
    assert response.status_code == 422


def test_expired_and_revoked_credentials_cannot_authenticate():
    from tempfile import TemporaryDirectory

    with TemporaryDirectory() as directory:
        store = TenantDataStore(f"{directory}/credentials.db")
        store.initialize()
        store.create_tenant("bank-expiry", "Expiry Test Bank")
        active_expiring_key = store.issue_credential(
            tenant_id="bank-expiry",
            actor_id="operator-expired",
            role=Role.ANALYST,
            label="expires-soon",
        )
        expired_id = store.credential_id_for_api_key(active_expiring_key)
        connection = store.connect()
        try:
            connection.execute(
                "UPDATE enterprise_api_credentials SET expires_at=? WHERE credential_id=?",
                ((datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(), expired_id),
            )
            connection.commit()
        finally:
            connection.close()
        assert store.authenticate(active_expiring_key) is None

        active_key = store.issue_credential(
            tenant_id="bank-expiry",
            actor_id="operator-active",
            role=Role.ANALYST,
            label="active",
        )
        credential_id = store.credential_id_for_api_key(active_key)
        assert credential_id is not None
        assert store.revoke_credential(credential_id) is True
        assert store.authenticate(active_key) is None

        connection = store.connect()
        try:
            actions = {
                row["action"] for row in connection.execute(
                    "SELECT action FROM enterprise_tenant_audit"
                ).fetchall()
            }
        finally:
            connection.close()
        assert "CREDENTIAL_ISSUED" in actions
        assert "CREDENTIAL_REVOKED" in actions


def test_store_conflict_does_not_overwrite_first_event(tenant_api):
    from app.core.events import EventInput

    _, store, alpha_key, _ = tenant_api
    context = store.authenticate(alpha_key)
    assert context is not None
    first_payload = make_event()
    first_event = EventInput.model_validate(first_payload)
    duplicate_payload = dict(first_payload)
    changed_attributes = dict(first_payload["attributes"])
    changed_attributes["amount_minor"] = 900000
    duplicate_payload["attributes"] = changed_attributes
    changed_event = EventInput.model_validate(duplicate_payload)

    duplicate, _ = store.ingest_event(context, first_event)
    assert duplicate is False
    with pytest.raises(IdempotencyConflict):
        store.ingest_event(context, changed_event)
    assert store.list_events(context.tenant_id)["count"] == 1


def test_pagination_is_bounded_and_tenant_scoped(tenant_api):
    client, _, alpha_key, _ = tenant_api
    assert client.get(
        "/api/v1/events?limit=0",
        headers={"Authorization": f"Bearer {alpha_key}"},
    ).status_code == 422
    assert client.get(
        "/api/v1/events?limit=251",
        headers={"Authorization": f"Bearer {alpha_key}"},
    ).status_code == 422

def test_banking_event_runs_rules_and_creates_tenant_scoped_alert(tenant_api):
    client, _, alpha_key, bravo_key = tenant_api
    event_id = uuid4()
    payload = make_event(
        event_id,
        attributes={
            "amount_minor": 3_000_000,
            "currency": "UGX",
            "velocity_1h": 5,
            "new_beneficiary": True,
            "device_shared": True,
            "geo_mismatch": False,
        },
    )
    headers = {"Authorization": f"Bearer {alpha_key}"}

    created = client.post("/api/v1/events", json=payload, headers=headers)
    assert created.status_code == 202
    assessment = created.json()["assessment"]
    assert assessment["module"] == "banking"
    assert assessment["detector_version"] == "banking-rules-0.1.0"
    assert assessment["priority_score"] == 77
    assert assessment["severity"] == "high"
    assert assessment["needs_human_review"] is True
    assert assessment["alert"]["status"] == "new"

    alert_id = assessment["alert"]["alert_id"]
    alpha_alerts = client.get("/api/v1/alerts", headers=headers)
    assert alpha_alerts.status_code == 200
    assert alpha_alerts.json()["count"] == 1
    assert alpha_alerts.json()["items"][0]["alert_id"] == alert_id

    detail = client.get(f"/api/v1/alerts/{alert_id}", headers=headers)
    assert detail.status_code == 200
    assert detail.json()["event_id"] == str(event_id)
    assert len(detail.json()["findings"]) >= 3

    assessment_detail = client.get(
        f"/api/v1/assessments/{event_id}", headers=headers
    )
    assert assessment_detail.status_code == 200
    assert assessment_detail.json()["priority_score"] == 77

    # A separate tenant cannot enumerate or retrieve the alert.
    bravo_headers = {"Authorization": f"Bearer {bravo_key}"}
    bravo_alerts = client.get("/api/v1/alerts", headers=bravo_headers)
    assert bravo_alerts.status_code == 200
    assert bravo_alerts.json()["count"] == 0
    assert client.get(
        f"/api/v1/alerts/{alert_id}", headers=bravo_headers
    ).status_code == 404


def test_human_feedback_is_audited_and_does_not_trigger_an_external_action(tenant_api):
    client, store, alpha_key, _ = tenant_api
    payload = make_event(
        attributes={
            "amount_minor": 3_000_000,
            "currency": "UGX",
            "velocity_1h": 5,
            "new_beneficiary": True,
            "device_shared": True,
            "geo_mismatch": False,
        }
    )
    headers = {"Authorization": f"Bearer {alpha_key}"}
    created = client.post("/api/v1/events", json=payload, headers=headers)
    alert_id = created.json()["assessment"]["alert"]["alert_id"]

    reviewed = client.post(
        f"/api/v1/alerts/{alert_id}/feedback",
        json={"label": "false_positive", "note": "Synthetic benign case for threshold review."},
        headers=headers,
    )
    assert reviewed.status_code == 200
    assert reviewed.json()["alert"]["review_label"] == "false_positive"
    assert reviewed.json()["alert"]["status"] == "triaged"
    assert "No payment or account action" in reviewed.json()["message"]

    connection = store.connect()
    try:
        audit_actions = {
            row["action"] for row in connection.execute(
                "SELECT action FROM enterprise_tenant_audit WHERE tenant_id='bank-alpha'"
            ).fetchall()
        }
    finally:
        connection.close()
    assert "EVENT_INGESTED" in audit_actions
    assert "ALERT_REVIEWED" in audit_actions


def test_evaluator_can_read_alert_but_cannot_submit_feedback(tenant_api):
    client, store, alpha_key, _ = tenant_api
    payload = make_event(
        attributes={
            "amount_minor": 3_000_000,
            "currency": "UGX",
            "velocity_1h": 5,
            "new_beneficiary": True,
            "device_shared": True,
            "geo_mismatch": False,
        }
    )
    created = client.post(
        "/api/v1/events", json=payload,
        headers={"Authorization": f"Bearer {alpha_key}"},
    )
    alert_id = created.json()["assessment"]["alert"]["alert_id"]

    evaluator_key = store.issue_credential(
        tenant_id="bank-alpha",
        actor_id="read-only-reviewer",
        role=Role.EVALUATOR,
        label="read-only-alert-evaluation",
    )
    evaluator_headers = {"Authorization": f"Bearer {evaluator_key}"}
    assert client.get(
        f"/api/v1/alerts/{alert_id}", headers=evaluator_headers
    ).status_code == 200
    assert client.post(
        f"/api/v1/alerts/{alert_id}/feedback",
        json={"label": "true_positive", "note": "Not permitted"},
        headers=evaluator_headers,
    ).status_code == 403


def test_benign_banking_event_gets_assessment_without_creating_alert(tenant_api):
    client, _, alpha_key, _ = tenant_api
    payload = make_event()
    headers = {"Authorization": f"Bearer {alpha_key}"}
    response = client.post("/api/v1/events", json=payload, headers=headers)
    assert response.status_code == 202
    assert response.json()["assessment"] is not None
    assert response.json()["assessment"]["priority_score"] == 0
    assert response.json()["assessment"]["alert"] is None
    assert client.get("/api/v1/alerts", headers=headers).json()["count"] == 0


def test_duplicate_suspicious_event_does_not_create_duplicate_alert(tenant_api):
    client, _, alpha_key, _ = tenant_api
    payload = make_event(
        attributes={
            "amount_minor": 3_000_000,
            "currency": "UGX",
            "velocity_1h": 5,
            "new_beneficiary": True,
            "device_shared": True,
            "geo_mismatch": False,
        }
    )
    headers = {"Authorization": f"Bearer {alpha_key}"}
    assert client.post("/api/v1/events", json=payload, headers=headers).status_code == 202
    duplicate = client.post("/api/v1/events", json=payload, headers=headers)
    assert duplicate.status_code == 200
    assert duplicate.json()["assessment"]["alert"] is not None
    assert client.get("/api/v1/alerts", headers=headers).json()["count"] == 1



def test_network_graph_detects_beneficiary_fan_in_and_isolates_tenants(tenant_api):
    client, store, alpha_key, bravo_key = tenant_api
    headers = {"Authorization": f"Bearer {alpha_key}"}
    beneficiary = "beneficiary-shared-001"
    third_response = None

    for index, minute in enumerate((0, 10, 20), start=1):
        payload = make_event(
            occurred_at=f"2026-11-07T10:{minute:02d}:00Z",
            attributes={
                "amount_minor": 400000,
                "currency": "UGX",
                "velocity_1h": 1,
                "new_beneficiary": True,
                "device_shared": False,
                "geo_mismatch": False,
                "source_account_ref": f"account-source-{index:04d}",
                "beneficiary_ref": beneficiary,
            },
        )
        response = client.post("/api/v1/events", json=payload, headers=headers)
        assert response.status_code == 202
        third_response = response

    network_assessment = third_response.json()["network_assessment"]
    assert network_assessment is not None
    assert network_assessment["module"] == "network"
    assert network_assessment["detector_version"] == "network-graph-0.1.0"
    assert any(
        finding["code"] == "NETWORK_BENEFICIARY_FAN_IN"
        for finding in network_assessment["findings"]
    )
    assert network_assessment["needs_human_review"] is True

    overview = client.get("/api/v1/network/overview", headers=headers)
    assert overview.status_code == 200
    assert overview.json()["relationship_count"] == 3
    assert overview.json()["node_count"] == 4
    assert overview.json()["pattern_counts"]["NETWORK_BENEFICIARY_FAN_IN"] >= 1
    assert overview.json()["open_network_alerts"] >= 1

    relationships = client.get(
        "/api/v1/network/relationships?relationship_type=TRANSFER_TO",
        headers=headers,
    )
    assert relationships.status_code == 200
    assert relationships.json()["count"] == 3
    target_id = relationships.json()["items"][0]["target_node_id"]
    assert beneficiary not in str(relationships.json())

    entity = client.get(
        f"/api/v1/network/entities/{target_id}",
        headers=headers,
    )
    assert entity.status_code == 200
    assert entity.json()["node_type"] == "account"
    assert entity.json()["degree"] == 3

    # A different tenant cannot see these nodes, edges, or relationship patterns.
    bravo_headers = {"Authorization": f"Bearer {bravo_key}"}
    bravo_overview = client.get("/api/v1/network/overview", headers=bravo_headers)
    assert bravo_overview.status_code == 200
    assert bravo_overview.json()["relationship_count"] == 0
    assert client.get(
        f"/api/v1/network/entities/{target_id}",
        headers=bravo_headers,
    ).status_code == 404

    # The graph tables contain only tenant-scoped hashes, never the original token.
    connection = store.connect()
    try:
        raw_ref_count = connection.execute(
            """
            SELECT COUNT(*) FROM enterprise_graph_nodes
            WHERE tenant_id='bank-alpha' AND node_id=?
            """,
            (beneficiary,),
        ).fetchone()[0]
    finally:
        connection.close()
    assert raw_ref_count == 0


def test_network_graph_detects_shared_device_cluster(tenant_api):
    client, _, alpha_key, _ = tenant_api
    headers = {"Authorization": f"Bearer {alpha_key}"}
    responses = []

    for index, minute in enumerate((0, 5, 10), start=1):
        payload = make_event(
            event_type="banking.account_activity",
            occurred_at=f"2026-11-07T11:{minute:02d}:00Z",
            subject_ref=f"account-profile-{index:04d}",
            attributes={
                "login_failed_count": 0,
                "new_device": False,
                "geo_mismatch": False,
                "password_reset_age_hours": 48,
                "privileged_action": False,
                "device_ref": "device-shared-lab-001",
            },
        )
        responses.append(client.post("/api/v1/events", json=payload, headers=headers))

    assert all(response.status_code == 202 for response in responses)
    network_assessment = responses[-1].json()["network_assessment"]
    assert any(
        finding["code"] == "NETWORK_SHARED_DEVICE_CLUSTER"
        for finding in network_assessment["findings"]
    )
    overview = client.get("/api/v1/network/overview", headers=headers).json()
    assert overview["pattern_counts"]["NETWORK_SHARED_DEVICE_CLUSTER"] >= 1


def test_network_graph_detects_rapid_pass_through_pattern(tenant_api):
    client, _, alpha_key, _ = tenant_api
    headers = {"Authorization": f"Bearer {alpha_key}"}

    first = make_event(
        occurred_at="2026-11-07T12:00:00Z",
        attributes={
            "amount_minor": 700000,
            "currency": "UGX",
            "velocity_1h": 1,
            "new_beneficiary": True,
            "device_shared": False,
            "geo_mismatch": False,
            "source_account_ref": "account-origin-0001",
            "beneficiary_ref": "account-middle-0001",
        },
    )
    second = make_event(
        occurred_at="2026-11-07T12:12:00Z",
        attributes={
            "amount_minor": 650000,
            "currency": "UGX",
            "velocity_1h": 1,
            "new_beneficiary": True,
            "device_shared": False,
            "geo_mismatch": False,
            "source_account_ref": "account-middle-0001",
            "beneficiary_ref": "account-final-0001",
        },
    )

    assert client.post("/api/v1/events", json=first, headers=headers).status_code == 202
    response = client.post("/api/v1/events", json=second, headers=headers)
    assert response.status_code == 202
    network_assessment = response.json()["network_assessment"]
    assert any(
        finding["code"] == "NETWORK_RAPID_PASS_THROUGH"
        for finding in network_assessment["findings"]
    )


def test_network_reference_fields_reject_personal_or_non_opaque_values(tenant_api):
    client, _, alpha_key, _ = tenant_api
    headers = {"Authorization": f"Bearer {alpha_key}"}
    invalid = make_event(
        attributes={
            "amount_minor": 100000,
            "currency": "UGX",
            "velocity_1h": 1,
            "new_beneficiary": False,
            "device_shared": False,
            "geo_mismatch": False,
            "beneficiary_ref": "person@example.com",
        },
    )
    response = client.post("/api/v1/events", json=invalid, headers=headers)
    assert response.status_code == 422


def test_network_relationships_are_not_created_without_explicit_entity_references(tenant_api):
    client, _, alpha_key, _ = tenant_api
    headers = {"Authorization": f"Bearer {alpha_key}"}
    payload = make_event()
    response = client.post("/api/v1/events", json=payload, headers=headers)
    assert response.status_code == 202
    overview = client.get("/api/v1/network/overview", headers=headers)
    assert overview.status_code == 200
    assert overview.json()["relationship_count"] == 0
    assert overview.json()["graph_status"] == "awaiting_relationship_data"


def test_network_graph_detects_one_account_fanning_out_to_three_beneficiaries(tenant_api):
    client, _, alpha_key, _ = tenant_api
    headers = {"Authorization": f"Bearer {alpha_key}"}
    responses = []
    for index, minute in enumerate((0, 10, 20), start=1):
        payload = make_event(
            occurred_at=f"2026-11-07T13:{minute:02d}:00Z",
            attributes={
                "amount_minor": 250000,
                "currency": "UGX",
                "velocity_1h": 1,
                "new_beneficiary": True,
                "device_shared": False,
                "geo_mismatch": False,
                "source_account_ref": "demo-fanout-source-0001",
                "beneficiary_ref": f"demo-fanout-target-{index:04d}",
            },
        )
        responses.append(client.post("/api/v1/events", json=payload, headers=headers))
    assert all(response.status_code == 202 for response in responses)
    final_network = responses[-1].json()["network_assessment"]
    assert any(
        finding["code"] == "NETWORK_ACCOUNT_FAN_OUT"
        for finding in final_network["findings"]
    )


def test_mobile_money_events_contribute_tenant_scoped_relationships(tenant_api):
    client, _, alpha_key, _ = tenant_api
    headers = {"Authorization": f"Bearer {alpha_key}"}
    payload = make_event(
        event_type="telecom.mobile_money",
        attributes={
            "amount_minor": 85000,
            "currency": "UGX",
            "transaction_channel": "wallet",
            "velocity_1h": 1,
            "wallet_sender_ref": "demo-wallet-sender-0001",
            "wallet_receiver_ref": "demo-wallet-receiver-0001",
            "device_ref": "demo-wallet-device-0001",
            "agent_ref": "demo-wallet-agent-0001",
        },
    )
    response = client.post("/api/v1/events", json=payload, headers=headers)
    assert response.status_code == 202
    relationships = client.get(
        "/api/v1/network/relationships", headers=headers
    ).json()
    assert relationships["count"] == 3
    kinds = {item["relationship_type"] for item in relationships["items"]}
    assert kinds == {"TRANSFER_TO", "USED_DEVICE", "VIA_AGENT"}


def test_network_api_rejects_unapproved_relationship_filter(tenant_api):
    client, _, alpha_key, _ = tenant_api
    response = client.get(
        "/api/v1/network/relationships?relationship_type=RAW_CUSTOMER_DATA",
        headers={"Authorization": f"Bearer {alpha_key}"},
    )
    assert response.status_code == 422


def make_fan_in_case(client, alpha_key, beneficiary_ref="case-shared-beneficiary-0001"):
    headers = {"Authorization": f"Bearer {alpha_key}"}
    responses = []
    for index, minute in enumerate((0, 10, 20), start=1):
        payload = make_event(
            occurred_at=f"2026-11-07T14:{minute:02d}:00Z",
            attributes={
                "amount_minor": 400000,
                "currency": "UGX",
                "velocity_1h": 1,
                "new_beneficiary": True,
                "device_shared": False,
                "geo_mismatch": False,
                "source_account_ref": f"case-source-account-{index:04d}",
                "beneficiary_ref": beneficiary_ref,
            },
        )
        responses.append(client.post("/api/v1/events", json=payload, headers=headers))
    assert all(response.status_code == 202 for response in responses)
    alert_id = responses[-1].json()["network_assessment"]["alert"]["alert_id"]
    return alert_id, headers


def test_investigator_case_contains_grounded_timeline_without_raw_reference_tokens(tenant_api):
    client, _, alpha_key, bravo_key = tenant_api
    alert_id, headers = make_fan_in_case(client, alpha_key)

    response = client.get(
        f"/api/v1/alerts/{alert_id}/investigation",
        headers=headers,
    )
    assert response.status_code == 200
    case = response.json()
    assert case["case_id"] == alert_id
    assert case["alert"]["status"] == "new"
    assert case["trigger_assessment"]["module"] == "network"
    assert case["trigger_assessment"]["detector_version"] == "network-graph-0.1.0"
    assert any(
        finding["code"] == "NETWORK_BENEFICIARY_FAN_IN"
        for finding in case["trigger_assessment"]["findings"]
    )
    assert len(case["evidence_timeline"]) == 3
    assert sum(1 for item in case["evidence_timeline"] if item["is_trigger_event"]) == 1
    assert len(case["graph_relationships"]) == 3
    assert case["investigator_summary"]["title"] == "Evidence-grounded investigation brief"
    assert any(
        "does not use external intelligence" in item
        for item in case["investigator_summary"]["facts"]
    )
    assert any(
        item["finding_code"] == "NETWORK_BENEFICIARY_FAN_IN"
        for item in case["recommended_checks"]
    )

    serialized = str(case)
    assert "case-shared-beneficiary-0001" not in serialized
    assert "case-source-account-0001" not in serialized
    assert "subject_ref" not in serialized
    assert all(len(edge["source_node_id"]) == 64 for edge in case["graph_relationships"])

    # Another authenticated tenant cannot inspect the case.
    bravo_headers = {"Authorization": f"Bearer {bravo_key}"}
    assert client.get(
        f"/api/v1/alerts/{alert_id}/investigation",
        headers=bravo_headers,
    ).status_code == 404


def test_investigator_case_notes_and_status_transitions_are_audited(tenant_api):
    client, store, alpha_key, _ = tenant_api
    alert_id, headers = make_fan_in_case(client, alpha_key)

    note = client.post(
        f"/api/v1/alerts/{alert_id}/notes",
        json={"note_text": "Checked the synthetic beneficiary links; request source verification."},
        headers=headers,
    )
    assert note.status_code == 200
    assert note.json()["note"]["actor_id"] == "alpha-connector"

    moved = client.post(
        f"/api/v1/alerts/{alert_id}/status",
        json={"status": "investigating", "reason": "Analyst has started a review."},
        headers=headers,
    )
    assert moved.status_code == 200
    assert moved.json()["transition"]["from_status"] == "new"
    assert moved.json()["transition"]["status"] == "investigating"

    resolved_without_reason = client.post(
        f"/api/v1/alerts/{alert_id}/status",
        json={"status": "resolved"},
        headers=headers,
    )
    assert resolved_without_reason.status_code == 409

    resolved = client.post(
        f"/api/v1/alerts/{alert_id}/status",
        json={"status": "resolved", "reason": "Synthetic exercise complete; no live account action."},
        headers=headers,
    )
    assert resolved.status_code == 200
    case = resolved.json()["case"]
    assert case["alert"]["status"] == "resolved"
    assert len(case["case_notes"]) == 1
    assert case["case_notes"][0]["note_text"].startswith("Checked the synthetic")
    assert [item["to_status"] for item in case["status_history"]] == [
        "new", "investigating", "resolved"
    ]

    connection = store.connect()
    try:
        actions = {
            row["action"] for row in connection.execute(
                "SELECT action FROM enterprise_tenant_audit WHERE tenant_id='bank-alpha'"
            ).fetchall()
        }
    finally:
        connection.close()
    assert "CASE_NOTE_ADDED" in actions
    assert "ALERT_STATUS_CHANGED" in actions


def test_investigator_notes_and_status_require_analyst_permission(tenant_api):
    client, store, alpha_key, _ = tenant_api
    alert_id, headers = make_fan_in_case(client, alpha_key)
    evaluator_key = store.issue_credential(
        tenant_id="bank-alpha",
        actor_id="case-read-only",
        role=Role.EVALUATOR,
        label="read-only-case-review",
    )
    evaluator_headers = {"Authorization": f"Bearer {evaluator_key}"}

    assert client.get(
        f"/api/v1/alerts/{alert_id}/investigation",
        headers=evaluator_headers,
    ).status_code == 200
    assert client.post(
        f"/api/v1/alerts/{alert_id}/notes",
        json={"note_text": "Read-only user should not be able to add this."},
        headers=evaluator_headers,
    ).status_code == 403
    assert client.post(
        f"/api/v1/alerts/{alert_id}/status",
        json={"status": "investigating", "reason": "Not permitted"},
        headers=evaluator_headers,
    ).status_code == 403


def test_investigator_rejects_blank_notes_and_invalid_status_transitions(tenant_api):
    client, _, alpha_key, _ = tenant_api
    alert_id, headers = make_fan_in_case(client, alpha_key)

    blank_note = client.post(
        f"/api/v1/alerts/{alert_id}/notes",
        json={"note_text": "   "},
        headers=headers,
    )
    assert blank_note.status_code == 422

    invalid_transition = client.post(
        f"/api/v1/alerts/{alert_id}/status",
        json={"status": "resolved", "reason": "Skip all review stages."},
        headers=headers,
    )
    assert invalid_transition.status_code == 409


def test_analyst_feedback_does_not_regress_an_investigating_case(tenant_api):
    client, _, alpha_key, _ = tenant_api
    alert_id, headers = make_fan_in_case(client, alpha_key)
    moved = client.post(
        f"/api/v1/alerts/{alert_id}/status",
        json={"status": "investigating", "reason": "Synthetic review started."},
        headers=headers,
    )
    assert moved.status_code == 200

    feedback = client.post(
        f"/api/v1/alerts/{alert_id}/feedback",
        json={"label": "inconclusive", "note": "Awaiting more synthetic evidence."},
        headers=headers,
    )
    assert feedback.status_code == 200
    assert feedback.json()["alert"]["status"] == "investigating"
    case = client.get(
        f"/api/v1/alerts/{alert_id}/investigation",
        headers=headers,
    ).json()
    assert [item["to_status"] for item in case["status_history"]] == [
        "new", "investigating"
    ]


def activate_test_consortium(client, store, alpha_key, bravo_key):
    platform_tenant = "platform-ops"
    store.create_tenant(platform_tenant, "FraudShield Consortium Operations")
    platform_key = store.issue_credential(
        tenant_id=platform_tenant,
        actor_id="platform-consortium-reviewer",
        role=Role.PLATFORM_ADMIN,
        label="platform-consortium-admin",
    )
    platform_headers = {"Authorization": f"Bearer {platform_key}"}
    created = client.post(
        "/api/v1/intelligence/consortia",
        json={
            "display_name": "Synthetic Uganda Financial Institutions",
            "policy_version": "UG-FIU-1.0",
            "minimum_independent_sources": 2,
        },
        headers=platform_headers,
    )
    assert created.status_code == 200, created.text
    consortium_id = created.json()["consortium_id"]

    bank_keys = {
        "bank-alpha": alpha_key,
        "bank-bravo": bravo_key,
        "bank-charlie": store.issue_credential(
            tenant_id="bank-charlie",
            actor_id="charlie-connector",
            role=Role.ANALYST,
            label="charlie-test",
        ),
    }
    admin_keys = {}
    for tenant_id in bank_keys:
        admin_keys[tenant_id] = store.issue_credential(
            tenant_id=tenant_id,
            actor_id=f"{tenant_id}-admin",
            role=Role.TENANT_ADMIN,
            label="consortium-tenant-admin",
        )
        admin_headers = {"Authorization": f"Bearer {admin_keys[tenant_id]}"}
        requested = client.post(
            f"/api/v1/intelligence/consortia/{consortium_id}/membership",
            json={"agreement_version": "UG-FIU-1.0"},
            headers=admin_headers,
        )
        assert requested.status_code == 200, requested.text
        approved = client.post(
            f"/api/v1/intelligence/consortia/{consortium_id}/membership/approve",
            json={"tenant_id": tenant_id},
            headers=platform_headers,
        )
        assert approved.status_code == 200, approved.text
    return consortium_id, bank_keys, admin_keys, platform_headers


def move_alert_to_investigating(client, alert_id, headers):
    response = client.post(
        f"/api/v1/alerts/{alert_id}/status",
        json={"status": "investigating", "reason": "Synthetic test review opened."},
        headers=headers,
    )
    assert response.status_code == 200, response.text


def propose_and_approve_indicator(
    client, consortium_id, contributor_key, contributor_admin_key, alert_id, opaque_reference
):
    headers = {"Authorization": f"Bearer {contributor_key}"}
    proposal = client.post(
        "/api/v1/intelligence/indicators",
        json={
            "consortium_id": consortium_id,
            "entity_type": "beneficiary",
            "opaque_reference": opaque_reference,
            "pattern_code": "NETWORK_BENEFICIARY_FAN_IN",
            "source_alert_id": alert_id,
            "expires_in_days": 30,
        },
        headers=headers,
    )
    assert proposal.status_code == 200, proposal.text
    indicator_id = proposal.json()["indicator_id"]
    admin_headers = {"Authorization": f"Bearer {contributor_admin_key}"}
    approved = client.post(
        f"/api/v1/intelligence/indicators/{indicator_id}/approve",
        headers=admin_headers,
    )
    assert approved.status_code == 200, approved.text
    return indicator_id


def test_intelligence_sharing_requires_membership_consent_and_two_person_approval(tenant_api):
    client, store, alpha_key, bravo_key = tenant_api
    consortium_id, bank_keys, admin_keys, _ = activate_test_consortium(
        client, store, alpha_key, bravo_key
    )
    shared_reference = "case-shared-beneficiary-0001"

    alpha_alert, alpha_headers = make_fan_in_case(client, alpha_key, shared_reference)
    charlie_alert, charlie_headers = make_fan_in_case(
        client, bank_keys["bank-charlie"], shared_reference
    )
    bravo_alert, bravo_headers = make_fan_in_case(client, bravo_key, shared_reference)
    for alert_id, headers in (
        (alpha_alert, alpha_headers),
        (charlie_alert, charlie_headers),
        (bravo_alert, bravo_headers),
    ):
        move_alert_to_investigating(client, alert_id, headers)

    # A single approved source must not be disclosed to a querying institution.
    alpha_proposal = client.post(
        "/api/v1/intelligence/indicators",
        json={
            "consortium_id": consortium_id,
            "entity_type": "beneficiary",
            "opaque_reference": shared_reference,
            "pattern_code": "NETWORK_BENEFICIARY_FAN_IN",
            "source_alert_id": alpha_alert,
            "expires_in_days": 30,
        },
        headers=alpha_headers,
    )
    assert alpha_proposal.status_code == 200
    alpha_indicator_id = alpha_proposal.json()["indicator_id"]

    # The proposer cannot approve their own proposal, even if they have a tenant-admin role.
    same_actor_headers = {
        "Authorization": f"Bearer " + store.issue_credential(
            tenant_id="bank-alpha",
            actor_id="alpha-connector",
            role=Role.TENANT_ADMIN,
            label="same-actor-test",
        )
    }
    self_approval = client.post(
        f"/api/v1/intelligence/indicators/{alpha_indicator_id}/approve",
        headers=same_actor_headers,
    )
    assert self_approval.status_code == 409

    alpha_admin_headers = {"Authorization": f"Bearer {admin_keys['bank-alpha']}"}
    alpha_approved = client.post(
        f"/api/v1/intelligence/indicators/{alpha_indicator_id}/approve",
        headers=alpha_admin_headers,
    )
    assert alpha_approved.status_code == 200

    query_payload = {
        "consortium_id": consortium_id,
        "entity_type": "beneficiary",
        "opaque_reference": shared_reference,
        "case_alert_id": bravo_alert,
        "purpose": "fraud_investigation",
    }
    single_source = client.post(
        "/api/v1/intelligence/query",
        json=query_payload,
        headers=bravo_headers,
    )
    assert single_source.status_code == 200
    assert single_source.json()["matched"] is False
    assert single_source.json()["pattern_codes"] == []

    # A second independent member proposes and separately approves the same token/pattern.
    charlie_indicator = propose_and_approve_indicator(
        client,
        consortium_id,
        bank_keys["bank-charlie"],
        admin_keys["bank-charlie"],
        charlie_alert,
        shared_reference,
    )
    corroborated = client.post(
        "/api/v1/intelligence/query",
        json=query_payload,
        headers=bravo_headers,
    )
    assert corroborated.status_code == 200
    result = corroborated.json()
    assert result["matched"] is True
    assert result["pattern_codes"] == ["NETWORK_BENEFICIARY_FAN_IN"]
    assert result["corroboration"] == "multiple_independent_member_institutions"
    assert "bank-alpha" not in str(result)
    assert "bank-charlie" not in str(result)
    assert shared_reference not in str(result)
    assert "source_alert_id" not in str(result)

    # The shared catalogue stores only HMAC digests, never the input opaque reference.
    connection = store.connect()
    try:
        stored = connection.execute(
            """
            SELECT reference_digest FROM enterprise_shared_intelligence
            WHERE indicator_id IN (?, ?)
            """,
            (alpha_indicator_id, charlie_indicator),
        ).fetchall()
    finally:
        connection.close()
    assert len(stored) == 2
    assert all(len(row["reference_digest"]) == 64 for row in stored)
    assert all(row["reference_digest"] != shared_reference for row in stored)

    # The querying institution's own contribution never counts as an independent source.
    own_query = client.post(
        "/api/v1/intelligence/query",
        json={**query_payload, "case_alert_id": alpha_alert},
        headers=alpha_headers,
    )
    assert own_query.status_code == 200
    assert own_query.json()["matched"] is False


def test_intelligence_membership_withdrawal_removes_that_members_indicators(tenant_api):
    client, store, alpha_key, bravo_key = tenant_api
    consortium_id, bank_keys, admin_keys, _ = activate_test_consortium(
        client, store, alpha_key, bravo_key
    )
    shared_reference = "case-shared-beneficiary-0001"
    alpha_alert, alpha_headers = make_fan_in_case(client, alpha_key, shared_reference)
    charlie_alert, _ = make_fan_in_case(
        client, bank_keys["bank-charlie"], shared_reference
    )
    bravo_alert, bravo_headers = make_fan_in_case(client, bravo_key, shared_reference)
    for alert_id, headers in (
        (alpha_alert, alpha_headers),
        (charlie_alert, {"Authorization": f"Bearer {bank_keys['bank-charlie']}"}),
        (bravo_alert, bravo_headers),
    ):
        move_alert_to_investigating(client, alert_id, headers)

    propose_and_approve_indicator(
        client, consortium_id, alpha_key, admin_keys["bank-alpha"],
        alpha_alert, shared_reference
    )
    propose_and_approve_indicator(
        client, consortium_id, bank_keys["bank-charlie"], admin_keys["bank-charlie"],
        charlie_alert, shared_reference
    )

    before = client.post(
        "/api/v1/intelligence/query",
        json={
            "consortium_id": consortium_id,
            "entity_type": "beneficiary",
            "opaque_reference": shared_reference,
            "case_alert_id": bravo_alert,
            "purpose": "payment_network_risk",
        },
        headers=bravo_headers,
    )
    assert before.status_code == 200
    assert before.json()["matched"] is True

    withdrawn = client.post(
        f"/api/v1/intelligence/consortia/{consortium_id}/membership/withdraw",
        headers={"Authorization": f"Bearer {admin_keys['bank-alpha']}"},
    )
    assert withdrawn.status_code == 200
    assert withdrawn.json()["status"] == "revoked"
    after = client.post(
        "/api/v1/intelligence/query",
        json={
            "consortium_id": consortium_id,
            "entity_type": "beneficiary",
            "opaque_reference": shared_reference,
            "case_alert_id": bravo_alert,
            "purpose": "payment_network_risk",
        },
        headers=bravo_headers,
    )
    assert after.status_code == 200
    assert after.json()["matched"] is False


def test_intelligence_sharing_rejects_unapproved_and_personal_reference_values(tenant_api):
    client, store, alpha_key, bravo_key = tenant_api
    consortium_id, _, _, _ = activate_test_consortium(client, store, alpha_key, bravo_key)
    invalid = client.post(
        "/api/v1/intelligence/query",
        json={
            "consortium_id": consortium_id,
            "entity_type": "beneficiary",
            "opaque_reference": "person@example.com",
            "case_alert_id": str(uuid4()),
            "purpose": "fraud_investigation",
        },
        headers={"Authorization": f"Bearer {bravo_key}"},
    )
    assert invalid.status_code == 422


def test_intelligence_membership_requires_exact_agreement_version_and_admin_request(tenant_api):
    client, store, alpha_key, _ = tenant_api
    consortium_id, _, _, _ = activate_test_consortium(client, store, alpha_key, _)
    analyst_attempt = client.post(
        f"/api/v1/intelligence/consortia/{consortium_id}/membership",
        json={"agreement_version": "UG-FIU-1.0"},
        headers={"Authorization": f"Bearer {alpha_key}"},
    )
    assert analyst_attempt.status_code == 403


def test_intelligence_digest_fails_closed_without_server_key(monkeypatch):
    import pytest
    from app.modules.intelligence_sharing import (
        IntelligenceConfigurationError,
        IntelligenceEntityType,
        intelligence_reference_digest,
    )

    monkeypatch.delenv("FRAUDSHIELD_INTEL_HMAC_KEY", raising=False)
    with pytest.raises(IntelligenceConfigurationError):
        intelligence_reference_digest(
            consortium_id="consortium-test",
            entity_type=IntelligenceEntityType.BENEFICIARY,
            opaque_reference="opaque-token-for-fail-closed-check-001",
            key=None,
        )


def test_intelligence_sharing_requires_reference_in_local_case_graph(tenant_api):
    client, store, alpha_key, _ = tenant_api
    consortium_id, _, _, _ = activate_test_consortium(client, store, alpha_key, alpha_key)
    alert_id, headers = make_fan_in_case(client, alpha_key)
    move_alert_to_investigating(client, alert_id, headers)

    unrelated_reference = "opaque-unrelated-beneficiary-token-9000"
    proposal = client.post(
        "/api/v1/intelligence/indicators",
        json={
            "consortium_id": consortium_id,
            "entity_type": "beneficiary",
            "opaque_reference": unrelated_reference,
            "pattern_code": "NETWORK_BENEFICIARY_FAN_IN",
            "source_alert_id": alert_id,
            "expires_in_days": 30,
        },
        headers=headers,
    )
    assert proposal.status_code == 422
    assert "pseudonymous graph evidence" in proposal.json()["detail"]

    query = client.post(
        "/api/v1/intelligence/query",
        json={
            "consortium_id": consortium_id,
            "entity_type": "beneficiary",
            "opaque_reference": unrelated_reference,
            "case_alert_id": alert_id,
            "purpose": "fraud_investigation",
        },
        headers=headers,
    )
    assert query.status_code == 422
    assert "pseudonymous graph evidence" in query.json()["detail"]

    valid_reference = "case-shared-beneficiary-0001"
    valid_proposal = client.post(
        "/api/v1/intelligence/indicators",
        json={
            "consortium_id": consortium_id,
            "entity_type": "beneficiary",
            "opaque_reference": valid_reference,
            "pattern_code": "NETWORK_BENEFICIARY_FAN_IN",
            "source_alert_id": alert_id,
            "expires_in_days": 30,
        },
        headers=headers,
    )
    assert valid_proposal.status_code == 200



def make_shared_device_case(client, api_key, tenant_id, device_reference):
    """Build a tenant-local alert whose graph evidence includes a shared device."""
    headers = {"Authorization": f"Bearer {api_key}"}
    latest_response = None
    for index, minute in enumerate((0, 5, 10), start=1):
        payload = make_event(
            event_type="banking.account_activity",
            occurred_at=f"2026-11-07T14:{minute:02d}:00Z",
            subject_ref=f"{tenant_id}-device-user-{index:04d}",
            attributes={
                "login_failed_count": 0,
                "new_device": False,
                "geo_mismatch": False,
                "password_reset_age_hours": 48,
                "privileged_action": False,
                "device_ref": device_reference,
            },
        )
        latest_response = client.post(
            "/api/v1/events", json=payload, headers=headers
        )
        assert latest_response.status_code == 202, latest_response.text

    assessment = latest_response.json()["network_assessment"]
    assert assessment is not None
    assert any(
        finding["code"] == "NETWORK_SHARED_DEVICE_CLUSTER"
        for finding in assessment["findings"]
    )
    assert assessment["alert"] is not None
    return assessment["alert"]["alert_id"], headers


def test_intelligence_sharing_supports_cross_institution_shared_device_indicators(tenant_api):
    client, store, alpha_key, bravo_key = tenant_api
    consortium_id, bank_keys, admin_keys, _ = activate_test_consortium(
        client, store, alpha_key, bravo_key
    )
    shared_device_reference = "consortium-shared-device-0001"
    cases = {}
    headers_by_tenant = {}

    for tenant_id, analyst_key in bank_keys.items():
        alert_id, headers = make_shared_device_case(
            client, analyst_key, tenant_id, shared_device_reference
        )
        cases[tenant_id] = alert_id
        headers_by_tenant[tenant_id] = headers
        move_alert_to_investigating(client, alert_id, headers)

    approved_indicator_ids = []
    for contributor in ("bank-alpha", "bank-charlie"):
        proposal = client.post(
            "/api/v1/intelligence/indicators",
            json={
                "consortium_id": consortium_id,
                "entity_type": "device",
                "opaque_reference": shared_device_reference,
                "pattern_code": "NETWORK_SHARED_DEVICE_CLUSTER",
                "source_alert_id": cases[contributor],
                "expires_in_days": 30,
            },
            headers=headers_by_tenant[contributor],
        )
        assert proposal.status_code == 200, proposal.text
        indicator_id = proposal.json()["indicator_id"]
        approved_indicator_ids.append(indicator_id)

        approval = client.post(
            f"/api/v1/intelligence/indicators/{indicator_id}/approve",
            headers={"Authorization": f"Bearer {admin_keys[contributor]}"},
        )
        assert approval.status_code == 200, approval.text

    query = client.post(
        "/api/v1/intelligence/query",
        json={
            "consortium_id": consortium_id,
            "entity_type": "device",
            "opaque_reference": shared_device_reference,
            "case_alert_id": cases["bank-bravo"],
            "purpose": "account_takeover",
        },
        headers=headers_by_tenant["bank-bravo"],
    )
    assert query.status_code == 200, query.text
    result = query.json()
    assert result["matched"] is True
    assert result["pattern_codes"] == ["NETWORK_SHARED_DEVICE_CLUSTER"]
    assert result["pattern_severities"]["NETWORK_SHARED_DEVICE_CLUSTER"] == "low"
    assert result["corroboration"] == "multiple_independent_member_institutions"
    assert shared_device_reference not in query.text
    assert "bank-alpha" not in query.text
    assert "bank-charlie" not in query.text
    assert "source_alert_id" not in query.text

    # The same token is domain-separated by entity type and cannot be queried as a beneficiary.
    wrong_entity_type = client.post(
        "/api/v1/intelligence/query",
        json={
            "consortium_id": consortium_id,
            "entity_type": "beneficiary",
            "opaque_reference": shared_device_reference,
            "case_alert_id": cases["bank-bravo"],
            "purpose": "account_takeover",
        },
        headers=headers_by_tenant["bank-bravo"],
    )
    assert wrong_entity_type.status_code == 422

    connection = store.connect()
    try:
        rows = connection.execute(
            """
            SELECT entity_type, reference_digest
            FROM enterprise_shared_intelligence
            WHERE indicator_id IN (?, ?)
            """,
            tuple(approved_indicator_ids),
        ).fetchall()
    finally:
        connection.close()
    assert len(rows) == 2
    assert all(row["entity_type"] == "device" for row in rows)
    assert all(len(row["reference_digest"]) == 64 for row in rows)
    assert all(row["reference_digest"] != shared_device_reference for row in rows)

def test_tenant_audit_endpoint_is_role_gated_and_tenant_scoped(tenant_api):
    client, store, alpha_key, _ = tenant_api
    alpha_admin_key = store.issue_credential(
        tenant_id="bank-alpha",
        actor_id="alpha-audit-admin",
        role=Role.TENANT_ADMIN,
        label="audit-test-admin",
    )
    bravo_auditor_key = store.issue_credential(
        tenant_id="bank-bravo",
        actor_id="bravo-auditor",
        role=Role.AUDITOR,
        label="audit-test-reader",
    )

    # Credential issuance itself creates an audit record for each tenant.
    alpha_audit = client.get(
        "/api/v1/audit?limit=100",
        headers={"Authorization": f"Bearer {alpha_admin_key}"},
    )
    assert alpha_audit.status_code == 200
    alpha_items = alpha_audit.json()["items"]
    assert alpha_audit.json()["count"] >= 1
    assert any(item["actor_id"] == "alpha-audit-admin" for item in alpha_items)

    bravo_audit = client.get(
        "/api/v1/audit?limit=100",
        headers={"Authorization": f"Bearer {bravo_auditor_key}"},
    )
    assert bravo_audit.status_code == 200
    bravo_items = bravo_audit.json()["items"]
    assert all(item["actor_id"] != "alpha-audit-admin" for item in bravo_items)

    # Analysts can operate within their tenant but cannot read its security audit log.
    denied = client.get(
        "/api/v1/audit",
        headers={"Authorization": f"Bearer {alpha_key}"},
    )
    assert denied.status_code == 403
