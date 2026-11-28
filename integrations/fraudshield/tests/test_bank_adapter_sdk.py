from __future__ import annotations

import hashlib
import hmac
import json
import time
from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest

from examples.demo_core_banking_adapter import map_demo_transfer
from fraudshield_sdk import (
    GatewayClient,
    GatewayHTTPError,
    GatewayProtocolError,
    GatewayTransportError,
)
from fraudshield_sdk.events import synthetic_bank_scenarios


def event_payload() -> dict:
    return {
        "event_id": str(uuid4()),
        "event_type": "banking.transaction",
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "subject_ref": "opaque-customer-token-01",
        "attributes": {
            "amount_minor": 250000,
            "currency": "UGX",
            "new_beneficiary": True,
            "velocity_1h": 1,
            "source_account_ref": "opaque-source-account-01",
            "beneficiary_ref": "opaque-beneficiary-001",
        },
    }


def success_response(request: httpx.Request, status: str = "accepted", code: int = 202):
    body = json.loads(request.content)
    return httpx.Response(
        code,
        json={
            "status": status,
            "event_id": body["event_id"],
            "processing_ms": 17.25,
            "latency_target_ms": 200,
            "latency_budget_status": "met",
        },
        request=request,
    )


def make_client(handler, **overrides):
    return GatewayClient(
        base_url="https://sandbox.fraudshield.example",
        connector_id="bank-alpha-core",
        secret="test-only-secret-value-that-is-at-least-32-bytes",
        transport=httpx.MockTransport(handler),
        **overrides,
    )


def test_client_signs_the_exact_bytes_it_transmits():
    captured = []

    def handler(request):
        captured.append(request)
        return success_response(request)

    with make_client(handler, clock=lambda: 1794096000, nonce_factory=lambda: "sdk-nonce-000000001") as client:
        result = client.submit_event(event_payload())

    request = captured[0]
    path = request.url.path
    timestamp = request.headers["X-FraudShield-Timestamp"]
    nonce = request.headers["X-FraudShield-Nonce"]
    supplied = request.headers["X-FraudShield-Signature"]
    canonical = (
        b"POST\n" + path.encode() + b"\n" + timestamp.encode() +
        b"\n" + nonce.encode() + b"\n" + request.content
    )
    expected = hmac.new(
        b"test-only-secret-value-that-is-at-least-32-bytes",
        canonical,
        hashlib.sha256,
    ).hexdigest()

    assert supplied == "v1=" + expected
    assert request.headers["Content-Type"] == "application/json"
    assert result.status == "accepted"
    assert result.http_status == 202
    assert result.processing_ms == 17.25
    assert result.latency_budget_status == "met"
    assert result.round_trip_ms >= 0


def test_retry_preserves_event_bytes_and_event_id_but_uses_fresh_nonce():
    requests = []
    responses = iter([503, 202])
    nonces = iter(["sdk-nonce-000000001", "sdk-nonce-000000002"])

    def handler(request):
        requests.append(request)
        code = next(responses)
        if code == 503:
            return httpx.Response(503, json={"detail": {"code": "TEMPORARY_STORAGE_UNAVAILABLE"}}, request=request)
        return success_response(request)

    payload = event_payload()
    with make_client(
        handler,
        max_retries=1,
        backoff_seconds=0,
        sleep_fn=lambda _: None,
        clock=lambda: 1794096000,
        nonce_factory=lambda: next(nonces),
    ) as client:
        result = client.submit_event(payload)

    assert result.status == "accepted"
    assert len(requests) == 2
    assert requests[0].content == requests[1].content
    assert requests[0].headers["X-FraudShield-Nonce"] != requests[1].headers["X-FraudShield-Nonce"]
    assert json.loads(requests[0].content)["event_id"] == payload["event_id"]
    assert json.loads(requests[1].content)["event_id"] == payload["event_id"]


def test_transport_failure_can_retry_without_changing_business_event():
    requests = []
    count = 0

    def handler(request):
        nonlocal count
        requests.append(request)
        count += 1
        if count == 1:
            raise httpx.ConnectError("synthetic connection drop", request=request)
        return success_response(request)

    nonce_values = iter(["sdk-nonce-000000001", "sdk-nonce-000000002"])
    with make_client(
        handler,
        max_retries=1,
        backoff_seconds=0,
        sleep_fn=lambda _: None,
        nonce_factory=lambda: next(nonce_values),
    ) as client:
        result = client.submit_event(event_payload())

    assert result.status == "accepted"
    assert len(requests) == 2
    assert requests[0].content == requests[1].content
    assert requests[0].headers["X-FraudShield-Nonce"] != requests[1].headers["X-FraudShield-Nonce"]


def test_non_retryable_gateway_rejection_is_returned_without_retry():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            422,
            json={"detail": {"code": "INVALID_MINIMISED_EVENT", "message": "Rejected"}},
            request=request,
        )

    with make_client(handler, max_retries=3, backoff_seconds=0) as client:
        with pytest.raises(GatewayHTTPError) as error:
            client.submit_event(event_payload())

    assert error.value.status_code == 422
    assert error.value.error_code == "INVALID_MINIMISED_EVENT"
    assert len(calls) == 1
    assert "test-only-secret" not in str(error.value)


def test_transport_failure_exhaustion_raises_safe_error():
    def handler(request):
        raise httpx.ConnectError("synthetic connection drop", request=request)

    with make_client(
        handler, max_retries=1, backoff_seconds=0, sleep_fn=lambda _: None
    ) as client:
        with pytest.raises(GatewayTransportError):
            client.submit_event(event_payload())


@pytest.mark.parametrize(
    "change, message",
    [
        ({"source": "client-chosen-source"}, "unsupported root fields"),
        ({"tenant_id": "tenant-other"}, "unsupported root fields"),
        ({"event_type": "phishing.url"}, "enabled banking event type"),
    ],
)
def test_unsafe_root_fields_and_event_types_are_rejected_before_network(change, message):
    calls = []
    payload = event_payload()
    payload.update(change)

    def handler(request):
        calls.append(request)
        return success_response(request)

    with make_client(handler) as client:
        with pytest.raises(ValueError, match=message):
            client.submit_event(payload)
    assert calls == []


def test_raw_account_number_and_unknown_attributes_are_rejected():
    payload = event_payload()
    payload["attributes"]["account_number"] = "123456789"

    with make_client(lambda request: success_response(request)) as client:
        with pytest.raises(ValueError, match="attributes are not enabled"):
            client.submit_event(payload)


def test_opaque_reference_and_scalar_validation():
    payload = event_payload()
    payload["attributes"]["beneficiary_ref"] = "123456789"

    with make_client(lambda request: success_response(request)) as client:
        with pytest.raises(ValueError, match="opaque token-style"):
            client.submit_event(payload)

    payload = event_payload()
    payload["attributes"]["new_beneficiary"] = {"yes": True}
    with make_client(lambda request: success_response(request)) as client:
        with pytest.raises(ValueError, match="scalar values"):
            client.submit_event(payload)


def test_account_activity_contract_is_supported():
    payload = {
        "event_id": str(uuid4()),
        "event_type": "banking.account_activity",
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "subject_ref": "opaque-customer-token-02",
        "attributes": {
            "login_failed_count": 5,
            "new_device": True,
            "geo_mismatch": True,
            "password_reset_age_hours": 0.5,
            "session_age_seconds": 45,
            "mfa_result": "failed",
            "privileged_action": True,
            "device_ref": "opaque-device-reference-02",
            "session_ref": "opaque-session-reference-02",
        },
    }
    with make_client(lambda request: success_response(request)) as client:
        result = client.submit_event(payload)
    assert result.status == "accepted"


@pytest.mark.parametrize(
    "base_url",
    [
        "http://bank-gateway.example.org",
        "https://user:password@fraudshield.example.org",
        "https://fraudshield.example.org/?unsigned=yes",
        "https://fraudshield.example.org/prefix",
    ],
)
def test_non_local_plain_http_and_ambiguous_base_urls_are_rejected(base_url):
    with pytest.raises(ValueError):
        GatewayClient(
            base_url=base_url,
            connector_id="bank-alpha-core",
            secret="test-only-secret-value-that-is-at-least-32-bytes",
        )


def test_local_http_origin_is_permitted_for_development_only():
    def handler(request):
        return success_response(request)

    with GatewayClient(
        base_url="http://127.0.0.1:8000",
        connector_id="bank-alpha-core",
        secret="test-only-secret-value-that-is-at-least-32-bytes",
        transport=httpx.MockTransport(handler),
    ) as client:
        assert client.submit_event(event_payload()).status == "accepted"


def test_success_response_must_match_event_and_gateway_contract():
    payload = event_payload()

    def handler(request):
        return httpx.Response(
            202,
            json={"status": "accepted", "event_id": str(uuid4())},
            request=request,
        )

    with make_client(handler) as client:
        with pytest.raises(GatewayProtocolError):
            client.submit_event(payload)


def test_five_synthetic_scenarios_match_gateway_contract():
    scenarios = synthetic_bank_scenarios()
    assert len(scenarios) == 5
    assert len({scenario["event"]["event_id"] for scenario in scenarios}) == 5

    sent_names = []

    def handler(request):
        payload = json.loads(request.content)
        sent_names.append(payload["event_type"])
        return success_response(request)

    with make_client(handler) as client:
        for scenario in scenarios:
            result = client.submit_event(scenario["event"])
            assert result.event_id == scenario["event"]["event_id"]

    assert sent_names.count("banking.transaction") == 4
    assert sent_names.count("banking.account_activity") == 1


def test_demo_adapter_only_maps_pre_tokenised_input():
    record = {
        "event_id": str(uuid4()),
        "occurred_at": datetime.now(timezone.utc).isoformat(),
        "customer_token": "demo-customer-token-001",
        "source_account_token": "demo-source-account-token-001",
        "beneficiary_token": "demo-beneficiary-token-001",
        "amount_minor": 300000,
        "currency": "UGX",
        "channel": "mobile",
        "new_beneficiary": True,
        "velocity_1h": 2,
    }
    event = map_demo_transfer(record)
    assert event["event_type"] == "banking.transaction"
    assert event["attributes"]["source_account_ref"] == record["source_account_token"]
    assert event["subject_ref"] == record["customer_token"]

    record["account_number"] = "123456789"
    with pytest.raises(ValueError, match="safe demo adapter contract"):
        map_demo_transfer(record)


def test_gateway_rate_limit_response_is_returned_without_blind_retry():
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(
            429,
            headers={"Retry-After": "30", "X-FraudShield-RateLimit-Scope": "per_minute"},
            json={
                "detail": {
                    "code": "GATEWAY_RATE_LIMIT_EXCEEDED",
                    "scope": "per_minute",
                    "retry_after_seconds": 30,
                }
            },
            request=request,
        )

    with make_client(handler, max_retries=4, backoff_seconds=0) as client:
        with pytest.raises(GatewayHTTPError) as error:
            client.submit_event(event_payload())

    assert error.value.status_code == 429
    assert error.value.error_code == "GATEWAY_RATE_LIMIT_EXCEEDED"
    assert len(calls) == 1


def test_batch_submission_signs_exact_body_and_returns_per_event_results():
    events = [event_payload(), event_payload()]
    secret = "test-only-secret-value-that-is-at-least-32-bytes"
    seen = {}

    def handler(request: httpx.Request):
        seen["path"] = request.url.path
        seen["body"] = request.content
        payload = json.loads(request.content)
        timestamp = request.headers["X-FraudShield-Timestamp"]
        nonce = request.headers["X-FraudShield-Nonce"]
        signature = request.headers["X-FraudShield-Signature"]
        canonical = (
            f"POST\n{request.url.path}\n{timestamp}\n{nonce}\n".encode()
            + request.content
        )
        expected = "v1=" + hmac.new(
            secret.encode(), canonical, hashlib.sha256
        ).hexdigest()
        assert hmac.compare_digest(signature, expected)
        return httpx.Response(
            202,
            json={
                "status": "accepted",
                "batch_id": str(uuid4()),
                "batch_size": len(payload["events"]),
                "accepted_count": len(payload["events"]),
                "duplicate_count": 0,
                "results": [
                    {"event_id": event["event_id"], "status": "accepted"}
                    for event in payload["events"]
                ],
                "processing_ms": 31.5,
                "latency_target_ms": 186,
                "service_objective_ms": 200,
                "latency_budget_status": "met",
            },
            request=request,
        )

    client = GatewayClient(
        base_url="https://sandbox.fraudshield.example",
        connector_id="bank-alpha-core",
        secret=secret,
        transport=httpx.MockTransport(handler),
        max_retries=0,
    )
    try:
        result = client.submit_batch(events)
    finally:
        client.close()

    assert seen["path"] == "/api/v1/gateway/bank-alpha-core/events/batch"
    assert json.loads(seen["body"])["events"][0]["event_id"] == events[0]["event_id"]
    assert result.event_ids == tuple(event["event_id"] for event in events)
    assert result.status == "accepted"
    assert result.processing_ms == 31.5
    assert result.latency_budget_status == "met"


def test_batch_retry_preserves_exact_body_and_event_ids_but_changes_nonce():
    events = [event_payload(), event_payload()]
    requests = []
    secret = "test-only-secret-value-that-is-at-least-32-bytes"

    def handler(request: httpx.Request):
        requests.append({
            "body": request.content,
            "nonce": request.headers["X-FraudShield-Nonce"],
            "path": request.url.path,
        })
        if len(requests) == 1:
            return httpx.Response(503, json={"detail": {"code": "SCREENING_STORAGE_UNAVAILABLE"}}, request=request)
        payload = json.loads(request.content)
        return httpx.Response(
            202,
            json={
                "status": "accepted",
                "batch_size": 2,
                "accepted_count": 2,
                "duplicate_count": 0,
                "results": [
                    {"event_id": event["event_id"], "status": "accepted"}
                    for event in payload["events"]
                ],
                "processing_ms": 25.0,
                "latency_budget_status": "met",
            },
            request=request,
        )

    client = GatewayClient(
        base_url="https://sandbox.fraudshield.example",
        connector_id="bank-alpha-core",
        secret=secret,
        transport=httpx.MockTransport(handler),
        max_retries=1,
        backoff_seconds=0,
    )
    try:
        result = client.submit_batch(events)
    finally:
        client.close()

    assert result.status == "accepted"
    assert len(requests) == 2
    assert requests[0]["path"] == requests[1]["path"]
    assert requests[0]["body"] == requests[1]["body"]
    assert requests[0]["nonce"] != requests[1]["nonce"]


def test_batch_rejects_duplicate_event_ids_before_sending():
    event = event_payload()
    sent = []

    def handler(request: httpx.Request):
        sent.append(request)
        return httpx.Response(202, json={}, request=request)

    client = GatewayClient(
        base_url="https://sandbox.fraudshield.example",
        connector_id="bank-alpha-core",
        secret="test-only-secret-value-that-is-at-least-32-bytes",
        transport=httpx.MockTransport(handler),
    )
    try:
        with pytest.raises(ValueError, match="duplicate event_id"):
            client.submit_batch([event, event])
    finally:
        client.close()
    assert sent == []
