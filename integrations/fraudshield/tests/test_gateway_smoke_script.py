from __future__ import annotations

import json
import re

import pytest

from app.gateway import sign_request
from app.integration_api import GatewayEventPayload
from scripts.smoke_test_gateway_sandbox import (
    build_signature,
    build_synthetic_event_body,
    expected_secret_env,
    validate_sandbox_base_url,
)


def test_sandbox_smoke_event_matches_gateway_event_contract():
    body = build_synthetic_event_body()
    payload = GatewayEventPayload.model_validate(json.loads(body))
    assert payload.event_type.value == "banking.transaction"
    assert payload.attributes["currency"] == "UGX"
    assert payload.attributes["amount_minor"] == 150000


def test_sandbox_smoke_signature_matches_gateway_verifier():
    body = build_synthetic_event_body()
    path = "/api/v1/gateway/sample-bank-core/events"
    timestamp = "1794123456"
    nonce = "abcdefghijklmnopQRSTUV"
    secret = "s" * 48

    actual = build_signature(
        secret, path=path, timestamp=timestamp, nonce=nonce, body=body
    )
    expected = sign_request(
        secret,
        method="POST",
        path=path,
        timestamp=timestamp,
        nonce=nonce,
        body=body,
    )
    assert actual == expected
    assert re.fullmatch(r"v1=[0-9a-f]{64}", actual)


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com",
        "http://127.0.0.1.evil.example",
        "https://prod.example.test",
        "https://api.production.example.test",
        "https://user:password@sandbox.example.test",
        "https://sandbox.example.test/path",
        "https://sandbox.example.test?debug=1",
        "https://sandbox.example.test#fragment",
    ],
)
def test_sandbox_url_guard_rejects_unsafe_or_non_origin_urls(url):
    with pytest.raises(ValueError):
        validate_sandbox_base_url(url)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://127.0.0.1:8000", "http://127.0.0.1:8000"),
        ("http://localhost:8000/", "http://localhost:8000"),
        ("https://sandbox.example.test", "https://sandbox.example.test"),
    ],
)
def test_sandbox_url_guard_accepts_local_or_https_origins(url, expected):
    assert validate_sandbox_base_url(url) == expected


def test_secret_environment_name_is_bound_to_connector_id():
    assert expected_secret_env("sample-bank-core") == (
        "FRAUDSHIELD_GATEWAY_SECRET_SAMPLE_BANK_CORE"
    )
    with pytest.raises(ValueError):
        expected_secret_env("../production")
