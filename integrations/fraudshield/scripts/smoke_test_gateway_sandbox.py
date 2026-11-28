from __future__ import annotations

"""Sandbox-only synthetic HMAC smoke test for the FraudShield bank gateway."""

import argparse
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import time
import urllib.error
import urllib.request
from urllib.parse import urlsplit
from uuid import uuid4

CONNECTOR_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")
SECRET_ENV_PATTERN = re.compile(r"^FRAUDSHIELD_GATEWAY_SECRET_[A-Z0-9_]+$")
PRODUCTION_HOST_PATTERN = re.compile(r"(^|[.-])(prod|production)([.-]|$)")
LOCAL_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def validate_sandbox_base_url(value: str) -> str:
    """Accept only an origin; remote hosts must use HTTPS and cannot look production."""
    if not isinstance(value, str) or not value.strip():
        raise ValueError("sandbox URL is required")
    parsed = urlsplit(value.strip())
    if parsed.scheme not in {"https", "http"} or not parsed.hostname:
        raise ValueError("use an absolute HTTPS URL or a localhost HTTP URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("sandbox URL must not contain credentials, query parameters or fragments")
    if parsed.path not in {"", "/"}:
        raise ValueError("sandbox URL must be an origin without a path prefix")
    host = parsed.hostname.lower().rstrip(".")
    if parsed.scheme == "http" and host not in LOCAL_HOSTS:
        raise ValueError("HTTPS is required except for localhost development")
    if PRODUCTION_HOST_PATTERN.search(host):
        raise ValueError("production-like hostnames are refused by this sandbox-only utility")
    return f"{parsed.scheme}://{parsed.netloc}"


def expected_secret_env(connector_id: str) -> str:
    if not CONNECTOR_ID_PATTERN.fullmatch(connector_id):
        raise ValueError("connector ID must use lowercase letters, numbers and hyphens")
    return "FRAUDSHIELD_GATEWAY_SECRET_" + connector_id.upper().replace("-", "_")


def build_synthetic_event_body() -> bytes:
    return json.dumps({
        "event_id": str(uuid4()),
        "event_type": "banking.transaction",
        "occurred_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "subject_ref": "synthetic-sandbox-subject-0001",
        "correlation_id": None,
        "attributes": {
            "amount_minor": 150000,
            "currency": "UGX",
            "velocity_1h": 1,
            "new_beneficiary": False,
            "device_shared": False,
            "geo_mismatch": False,
        },
    }, separators=(",", ":"), sort_keys=True).encode("utf-8")


def build_signature(secret: str, *, path: str, timestamp: str, nonce: str, body: bytes) -> str:
    canonical = (
        b"POST\n" + path.encode("utf-8") + b"\n"
        + timestamp.encode("ascii") + b"\n" + nonce.encode("ascii") + b"\n"
        + body
    )
    return "v1=" + hmac.new(secret.encode("utf-8"), canonical, hashlib.sha256).hexdigest()


def main() -> int:
    parser = argparse.ArgumentParser(description="Send one synthetic signed event to a FraudShield sandbox.")
    parser.add_argument("--base-url", default=os.getenv("FRAUDSHIELD_SANDBOX_URL", "http://127.0.0.1:8000"))
    parser.add_argument("--connector-id", default=os.getenv("FRAUDSHIELD_SANDBOX_CONNECTOR_ID", ""))
    parser.add_argument("--secret-env", default=os.getenv("FRAUDSHIELD_SANDBOX_SECRET_ENV", ""))
    args = parser.parse_args()

    try:
        base = validate_sandbox_base_url(args.base_url)
        expected_env = expected_secret_env(args.connector_id)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    if args.secret_env != expected_env or not SECRET_ENV_PATTERN.fullmatch(args.secret_env):
        print("ERROR: --secret-env must name this connector's primary FRAUDSHIELD_GATEWAY_SECRET_* variable.", file=sys.stderr)
        return 2

    secret = os.getenv(args.secret_env, "")
    if len(secret.encode("utf-8")) < 32:
        print("ERROR: sandbox connector secret is missing or shorter than 32 bytes.", file=sys.stderr)
        return 2

    path = f"/api/v1/gateway/{args.connector_id}/events"
    timestamp = str(int(time.time()))
    nonce = secrets.token_urlsafe(24)
    body = build_synthetic_event_body()
    signature = build_signature(secret, path=path, timestamp=timestamp, nonce=nonce, body=body)
    request = urllib.request.Request(base + path, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "X-FraudShield-Timestamp": timestamp,
        "X-FraudShield-Nonce": nonce,
        "X-FraudShield-Signature": signature,
    })
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            result = json.loads(response.read().decode("utf-8"))
            expected_status = "duplicate" if response.status == 200 else "accepted"
            passed = response.status in (200, 202) and result.get("status") == expected_status
            if passed and result.get("event_id") != json.loads(body)["event_id"]:
                passed = False
            print(f"HTTP status: {response.status}")
            print(f"Event status: {result.get('status', 'unknown')}")
            print(f"Event ID: {result.get('event_id', 'not returned')}")
            print(f"Processing ms: {response.headers.get('X-FraudShield-Processing-Ms', 'not reported')}")
            print("SANDBOX SIGNED-EVENT TEST: PASS" if passed else "SANDBOX SIGNED-EVENT TEST: FAIL")
            return 0 if passed else 1
    except urllib.error.HTTPError as exc:
        print(f"Gateway rejected the synthetic test (HTTP {exc.code}): {exc.read(2048).decode(errors='replace')}", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        print(f"Sandbox smoke test could not complete: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
