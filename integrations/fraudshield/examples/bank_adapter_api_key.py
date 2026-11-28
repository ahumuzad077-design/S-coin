from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime, timezone
from uuid import uuid4

import httpx


def build_synthetic_event() -> dict[str, object]:
    """Build one fabricated banking transaction; never reads a bank data source."""
    return {
        "event_id": str(uuid4()),
        "event_type": "banking.transaction",
        "occurred_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        # The server replaces this value with the source identifier bound to the key.
        "source": "synthetic.adapter.example",
        "subject_ref": f"synthetic-subject-{uuid4().hex[:12]}",
        "attributes": {
            "amount_minor": 250000,
            "currency": "UGX",
            "new_beneficiary": False,
            "velocity_1h": 1,
            "device_shared": False,
            "geo_mismatch": False,
        },
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Send one synthetic event to an approved Fraud Shield sandbox."
    )
    parser.add_argument(
        "--confirm-synthetic-write",
        action="store_true",
        help="Required to submit the fabricated event.",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if not args.confirm_synthetic_write:
        print(
            "No request sent. Re-run with --confirm-synthetic-write to submit one synthetic event.",
            file=sys.stderr,
        )
        return 2

    base_url = os.getenv("FRAUDSHIELD_BASE_URL", "http://127.0.0.1:8000").strip().rstrip("/")
    api_key = os.getenv("FRAUDSHIELD_ADAPTER_API_KEY", "").strip()
    if not api_key.startswith("fs_adapter_"):
        print("FRAUDSHIELD_ADAPTER_API_KEY must contain the one-time bank adapter key.", file=sys.stderr)
        return 2
    if not base_url.startswith("https://") and not (
        base_url.startswith("http://127.0.0.1")
        or base_url.startswith("http://localhost")
    ):
        print("Remote sandbox URLs must use HTTPS.", file=sys.stderr)
        return 2

    event = build_synthetic_event()
    try:
        with httpx.Client(timeout=httpx.Timeout(2.0, connect=1.0)) as client:
            response = client.post(
                f"{base_url}/api/v1/events",
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                json=event,
            )
    except httpx.RequestError:
        print("Could not reach the configured Fraud Shield sandbox.", file=sys.stderr)
        return 1

    if response.status_code not in {200, 202}:
        try:
            detail = response.json().get("detail", "Request rejected")
        except ValueError:
            detail = "Request rejected"
        print(f"Sandbox rejected the synthetic event (HTTP {response.status_code}): {detail}", file=sys.stderr)
        return 1

    result = response.json()
    print(f"Status: {result.get('status', 'accepted')}")
    print(f"Event ID: {result.get('event_id', event['event_id'])}")
    print(f"Processing time: {result.get('processing_ms', 'not reported')} ms")
    print(f"Latency target: {result.get('latency_target_ms', 200)} ms")
    print(f"Latency budget: {result.get('latency_budget_status', 'not reported')}")
    print("The API key was not printed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
