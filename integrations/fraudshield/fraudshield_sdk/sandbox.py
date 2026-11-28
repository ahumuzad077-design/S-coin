from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any

from fraudshield_sdk import GatewayClient, GatewayError
from fraudshield_sdk.events import synthetic_bank_scenarios


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Send synthetic events to a configured FraudShield evaluation gateway."
    )
    parser.add_argument(
        "--scenario",
        choices=["all", "benign_transfer", "new_beneficiary_high_value",
                 "elevated_transfer_velocity", "shared_device_and_context_mismatch",
                 "account_takeover_pattern"],
        default="all",
    )
    parser.add_argument("--dry-run", action="store_true", help="Print synthetic payloads without making HTTP requests")
    parser.add_argument("--max-retries", type=int, default=2, choices=range(0, 6))
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    scenarios = synthetic_bank_scenarios()
    selected = scenarios if args.scenario == "all" else [
        scenario for scenario in scenarios if scenario["name"] == args.scenario
    ]

    if args.dry_run:
        for scenario in selected:
            print(scenario["name"])
            print(json.dumps(scenario["event"], indent=2, sort_keys=True))
        print(f"Prepared {len(selected)} synthetic event(s); no network request was made.")
        return 0

    base_url = os.getenv("FRAUDSHIELD_GATEWAY_URL", "")
    connector_id = os.getenv("FRAUDSHIELD_GATEWAY_CONNECTOR_ID", "")
    secret = os.getenv("FRAUDSHIELD_GATEWAY_SECRET", "")
    missing = [
        name for name, value in (
            ("FRAUDSHIELD_GATEWAY_URL", base_url),
            ("FRAUDSHIELD_GATEWAY_CONNECTOR_ID", connector_id),
            ("FRAUDSHIELD_GATEWAY_SECRET", secret),
        ) if not value
    ]
    if missing:
        print("Missing required environment variables: " + ", ".join(missing), file=sys.stderr)
        return 2

    try:
        with GatewayClient(
            base_url=base_url,
            connector_id=connector_id,
            secret=secret,
            max_retries=args.max_retries,
        ) as client:
            failures = 0
            for scenario in selected:
                try:
                    result = client.submit_event(scenario["event"])
                    server_time = (
                        f"{result.processing_ms:.3f} ms"
                        if result.processing_ms is not None else "not reported"
                    )
                    budget = result.latency_budget_status or "not reported"
                    print(
                        f"{scenario['name']}: {result.status} "
                        f"(HTTP {result.http_status}; server {server_time}; "
                        f"client round-trip {result.round_trip_ms:.3f} ms; "
                        f"200 ms target {budget})"
                    )
                except GatewayError as exc:
                    failures += 1
                    print(f"{scenario['name']}: failed ({exc})", file=sys.stderr)
            print(f"Completed {len(selected)} synthetic scenario(s); failures={failures}.")
            return 1 if failures else 0
    except (GatewayError, ValueError) as exc:
        print(f"Sandbox configuration or gateway error: {exc}", file=sys.stderr)
        return 2


def entrypoint() -> None:
    raise SystemExit(main())


if __name__ == "__main__":
    entrypoint()
