from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
import json
import math
import os
import secrets
import sys
import time
from typing import Any
from uuid import uuid4

import httpx

from fraudshield_sdk import GatewayClient, GatewayError, GatewayHTTPError, GatewayTransportError
from fraudshield_sdk.client import _validate_base_url


def nearest_rank_percentile(values: list[float], percentile: float) -> float | None:
    """Return the nearest-rank percentile; empty samples have no percentile."""
    if not 0 <= percentile <= 100:
        raise ValueError("percentile must be between 0 and 100")
    if not values:
        return None
    ordered = sorted(float(value) for value in values)
    if any(not math.isfinite(value) or value < 0 for value in ordered):
        raise ValueError("latency samples must be finite, non-negative numbers")
    rank = max(1, math.ceil((percentile / 100) * len(ordered)))
    return round(ordered[rank - 1], 3)


def synthetic_event(index: int, run_id: str, occurred_at: str | None = None) -> dict[str, Any]:
    """Build one fictional transfer with run-scoped opaque references."""
    suffix = f"{index:08d}"
    return {
        "event_id": str(uuid4()),
        "event_type": "banking.transaction",
        "occurred_at": occurred_at or datetime.now(timezone.utc).isoformat(),
        "subject_ref": f"loadtest-subject-{run_id}-{suffix}",
        "attributes": {
            "amount_minor": 100000 + (index % 1000),
            "currency": "UGX",
            "channel": "mobile",
            "new_beneficiary": index % 4 == 0,
            "velocity_1h": 1 + (index % 5),
            "device_shared": index % 7 == 0,
            "geo_mismatch": index % 11 == 0,
            "source_account_ref": f"loadtest-account-{run_id}-{suffix}",
            "beneficiary_ref": f"loadtest-beneficiary-{run_id}",
            "device_ref": f"loadtest-device-{run_id}-{index % 4}",
        },
    }


def _latency_block(values: list[float]) -> dict[str, float | int | None]:
    return {
        "count": len(values),
        "p50_ms": nearest_rank_percentile(values, 50),
        "p95_ms": nearest_rank_percentile(values, 95),
        "p99_ms": nearest_rank_percentile(values, 99),
        "max_ms": round(max(values), 3) if values else None,
    }


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Measure signed FraudShield sandbox gateway latency using synthetic events."
    )
    parser.add_argument("--requests", type=int, default=100, help="Synthetic events to submit (1–5000)")
    parser.add_argument("--concurrency", type=int, default=5, help="Concurrent batch requests (1–64)")
    parser.add_argument("--batch-size", type=int, default=10, help="Bank events per signed batch (1–25; use 1 for single-event mode)")
    parser.add_argument("--requests-per-second", type=float, default=5.0,
                        help="Paced batch launch rate (0.1–100 per second; defaults to 5)")
    parser.add_argument("--timeout-seconds", type=float, default=5.0)
    parser.add_argument(
        "--max-retries", type=int, default=0, choices=range(0, 6),
        help="Retries per signed request/batch; zero isolates first-attempt latency (default: 0)",
    )
    parser.add_argument("--target-ms", type=float, default=186.0, help="P95 server processing target in milliseconds (default: 186)")
    parser.add_argument("--fail-if-p95-exceeds-target", action="store_true")
    parser.add_argument(
        "--queue-drain-timeout-seconds", type=int, default=0,
        help="Poll bank queue telemetry for up to 0–120 seconds (requires admin key)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print one synthetic event and configuration; never send HTTP requests",
    )
    parser.add_argument(
        "--confirm-synthetic-write", action="store_true",
        help="Required to send synthetic events to a local or approved sandbox gateway",
    )
    return parser


def _queue_snapshot(base_url: str, admin_key: str, timeout_seconds: float) -> dict[str, Any]:
    try:
        with httpx.Client(
            base_url=_validate_base_url(base_url),
            timeout=httpx.Timeout(timeout_seconds),
            follow_redirects=False,
        ) as client:
            response = client.get(
                "/api/v1/bank/network/outbox?limit=1",
                headers={"Authorization": f"Bearer {admin_key}"},
            )
        if response.status_code != 200:
            return {"available": False, "http_status": response.status_code}
        payload = response.json()
        counts = payload.get("counts")
        if not isinstance(counts, dict):
            return {"available": False, "error": "queue_summary_missing"}
        return {
            "available": True,
            "counts": {
                status: int(counts.get(status, 0))
                for status in ("pending", "processing", "completed", "failed")
            },
            "total_jobs": int(payload.get("total_jobs", 0)),
            "oldest_pending_age_seconds": payload.get("oldest_pending_age_seconds"),
        }
    except (httpx.HTTPError, ValueError):
        return {"available": False, "error": "queue_telemetry_unavailable"}


def run_benchmark(args: argparse.Namespace, *, env: dict[str, str] | None = None) -> dict[str, Any]:
    environment = os.environ if env is None else env
    base_url = environment.get("FRAUDSHIELD_GATEWAY_URL", "")
    connector_id = environment.get("FRAUDSHIELD_GATEWAY_CONNECTOR_ID", "")
    secret = environment.get("FRAUDSHIELD_GATEWAY_SECRET", "")
    missing = [
        name for name, value in (
            ("FRAUDSHIELD_GATEWAY_URL", base_url),
            ("FRAUDSHIELD_GATEWAY_CONNECTOR_ID", connector_id),
            ("FRAUDSHIELD_GATEWAY_SECRET", secret),
        ) if not value
    ]
    if missing:
        raise ValueError("Missing required environment variables: " + ", ".join(missing))

    batch_size = getattr(args, "batch_size", 1)
    if type(batch_size) is not int or not 1 <= batch_size <= 25:
        raise ValueError("batch_size must be an integer between 1 and 25")
    event_count = args.requests
    batch_count = math.ceil(event_count / batch_size)

    run_id = secrets.token_hex(6)
    client_latencies: list[float] = []
    server_latencies: list[float] = []
    budget_counts = {"met": 0, "exceeded": 0, "not_reported": 0}
    error_counts: dict[str, int] = {}
    completed_batches = 0
    accepted_events = 0
    failed_events = 0
    started_wall = time.perf_counter()

    def submit(batch_index: int, gateway: GatewayClient) -> dict[str, Any]:
        first_event_index = batch_index * batch_size
        event_batch = [
            synthetic_event(index, run_id)
            for index in range(
                first_event_index,
                min(first_event_index + batch_size, event_count),
            )
        ]
        started = time.perf_counter()
        try:
            if batch_size == 1:
                result = gateway.submit_event(event_batch[0])
                accepted = 1
            else:
                result = gateway.submit_batch(event_batch)
                accepted = int(result.data.get("accepted_count", 0)) + int(
                    result.data.get("duplicate_count", 0)
                )
            return {
                "ok": True,
                "client_ms": (time.perf_counter() - started) * 1000,
                "server_ms": result.processing_ms,
                "budget": result.latency_budget_status,
                "events": len(event_batch),
                "accepted_events": accepted,
            }
        except GatewayHTTPError as exc:
            return {
                "ok": False,
                "client_ms": (time.perf_counter() - started) * 1000,
                "error": f"http_{exc.status_code}",
                "events": len(event_batch),
            }
        except GatewayTransportError:
            return {
                "ok": False,
                "client_ms": (time.perf_counter() - started) * 1000,
                "error": "transport_error",
                "events": len(event_batch),
            }
        except GatewayError:
            return {
                "ok": False,
                "client_ms": (time.perf_counter() - started) * 1000,
                "error": "gateway_protocol_error",
                "events": len(event_batch),
            }

    with GatewayClient(
        base_url=base_url,
        connector_id=connector_id,
        secret=secret,
        timeout_seconds=args.timeout_seconds,
        max_retries=args.max_retries,
    ) as gateway:
        with ThreadPoolExecutor(max_workers=args.concurrency) as executor:
            futures = []
            launch_started = time.perf_counter()
            for index in range(batch_count):
                scheduled_at = launch_started + index / args.requests_per_second
                delay = scheduled_at - time.perf_counter()
                if delay > 0:
                    time.sleep(delay)
                futures.append(executor.submit(submit, index, gateway))
            for future in as_completed(futures):
                item = future.result()
                completed_batches += 1
                client_latencies.append(float(item["client_ms"]))
                if item["ok"]:
                    accepted_events += int(item["accepted_events"])
                    if item["server_ms"] is not None:
                        server_latencies.append(float(item["server_ms"]))
                    budget = item["budget"] or "not_reported"
                    budget_counts[budget if budget in budget_counts else "not_reported"] += 1
                else:
                    failed_events += int(item["events"])
                    key = str(item["error"])
                    error_counts[key] = error_counts.get(key, 0) + 1

    elapsed = time.perf_counter() - started_wall
    failed_batches = sum(error_counts.values())
    report: dict[str, Any] = {
        "run_id": run_id,
        "mode": "synthetic_sandbox_batch_load" if batch_size > 1 else "synthetic_sandbox_single_event_load",
        "events_submitted": event_count,
        "batch_size": batch_size,
        "batches_submitted": batch_count,
        "batches_completed": completed_batches,
        "events_accepted_or_duplicate": accepted_events,
        "events_in_failed_batches": failed_events,
        "failed_batches": failed_batches,
        "error_counts": error_counts,
        "concurrency": args.concurrency,
        "batch_launches_per_second_limit": args.requests_per_second,
        "max_retries": args.max_retries,
        "elapsed_seconds": round(elapsed, 3),
        "throughput_batches_per_second": (
            round(completed_batches / elapsed, 3) if elapsed > 0 else None
        ),
        "throughput_events_per_second": (
            round((accepted_events + failed_events) / elapsed, 3) if elapsed > 0 else None
        ),
        "target_ms": args.target_ms,
        "client_round_trip": _latency_block(client_latencies),
        "server_processing": _latency_block(server_latencies),
        "server_latency_budget_counts": budget_counts,
        "server_p95_within_target": (
            nearest_rank_percentile(server_latencies, 95) <= args.target_ms
            if server_latencies else None
        ),
        "environment_notice": (
            "Synthetic events only. This report is not a production SLA or certification."
        ),
    }

    admin_key = environment.get("FRAUDSHIELD_BENCHMARK_ADMIN_API_KEY", "")
    if admin_key:
        snapshot = _queue_snapshot(base_url, admin_key, args.timeout_seconds)
        report["queue_snapshot"] = snapshot
        drain_started = time.perf_counter()
        drained = False
        if args.queue_drain_timeout_seconds > 0 and snapshot.get("available"):
            deadline = drain_started + args.queue_drain_timeout_seconds
            while time.perf_counter() < deadline:
                counts = snapshot.get("counts", {})
                if int(counts.get("pending", 0)) == 0 and int(counts.get("processing", 0)) == 0:
                    drained = True
                    break
                time.sleep(1)
                snapshot = _queue_snapshot(base_url, admin_key, args.timeout_seconds)
                report["queue_snapshot"] = snapshot
                if not snapshot.get("available"):
                    break
            if snapshot.get("available"):
                counts = snapshot.get("counts", {})
                drained = drained or (
                    int(counts.get("pending", 0)) == 0 and int(counts.get("processing", 0)) == 0
                )
            report["queue_drain"] = {
                "completed_within_timeout": drained,
                "observed_seconds": round(time.perf_counter() - drain_started, 3),
                "timeout_seconds": args.queue_drain_timeout_seconds,
            }
    else:
        report["queue_snapshot"] = {
            "available": False,
            "reason": "Set FRAUDSHIELD_BENCHMARK_ADMIN_API_KEY to read tenant-scoped queue metrics.",
        }
    return report


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if not 1 <= args.requests <= 5000:
        parser.error("--requests must be between 1 and 5000")
    if not 1 <= args.concurrency <= 64:
        parser.error("--concurrency must be between 1 and 64")
    if not 1 <= args.batch_size <= 25:
        parser.error("--batch-size must be between 1 and 25")
    if not math.isfinite(args.requests_per_second) or not 0.1 <= args.requests_per_second <= 100:
        parser.error("--requests-per-second must be between 0.1 and 100")
    if not 0.1 <= args.timeout_seconds <= 60:
        parser.error("--timeout-seconds must be between 0.1 and 60")
    if not math.isfinite(args.target_ms) or args.target_ms <= 0:
        parser.error("--target-ms must be a finite positive number")
    if not 0 <= args.queue_drain_timeout_seconds <= 120:
        parser.error("--queue-drain-timeout-seconds must be between 0 and 120")

    if args.dry_run:
        print("DRY RUN: no HTTP request will be sent.")
        print(json.dumps({
            "requests": args.requests,
            "events": args.requests,
            "batch_size": args.batch_size,
            "batches": math.ceil(args.requests / args.batch_size),
            "concurrency": args.concurrency,
            "batch_launches_per_second": args.requests_per_second,
            "target_ms": args.target_ms,
            "sample_event": synthetic_event(0, "dryrun000000"),
            "sample_batch": [
                synthetic_event(i, "dryrun000000")
                for i in range(min(args.batch_size, args.requests))
            ],
        }, indent=2, sort_keys=True))
        return 0

    if not args.confirm_synthetic_write:
        parser.error("sending synthetic events requires --confirm-synthetic-write")
    try:
        report = run_benchmark(args)
    except (GatewayError, ValueError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    if report["failed_batches"]:
        return 1
    if args.fail_if_p95_exceeds_target and report["server_p95_within_target"] is False:
        return 3
    if args.queue_drain_timeout_seconds and report.get("queue_drain", {}).get("completed_within_timeout") is False:
        return 4
    return 0


def entrypoint() -> None:
    raise SystemExit(main())


if __name__ == "__main__":
    entrypoint()
