#!/usr/bin/env python3
"""Generate privacy-safe synthetic transactions and a separate ground-truth file.

This creates a generic reference schema. Map the field names to FraudShield's actual
input contract before loading the records into the application. Ground-truth labels
are written separately and must NEVER be sent to the fraud-scoring endpoint.
"""
from __future__ import annotations

import argparse
import csv
import json
import random
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

TX_TYPES = ("P2P_TRANSFER", "CASH_IN", "CASH_OUT", "MERCHANT_PAYMENT", "BILL_PAYMENT")
CHANNELS = ("MOBILE_APP", "USSD", "AGENT", "WEB", "API")
LOCATIONS = ("KLA_CENTRAL", "KLA_NAKAWA", "WAKISO", "ENTEBBE", "JINJA", "MBARARA", "MASAKA", "GULU")


def utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def transaction_stream(
    *, count: int, fraud_rate: float, seed: int, shard_index: int, shard_count: int,
    start_time: datetime,
) -> Iterator[tuple[dict[str, Any], dict[str, str]]]:
    rng = random.Random(seed + shard_index * 1_000_003)
    account_count = 250_000
    device_count = 80_000
    base_time = start_time
    account_last_time: dict[str, datetime] = {}
    account_last_device: dict[str, str] = {}
    recent_inflow: dict[str, tuple[datetime, int]] = {}
    seen_customers: list[str] = []
    customers_with_inflow: list[str] = []

    for local_i in range(count):
        global_i = local_i * shard_count + shard_index
        tx_id = f"FS-S{shard_index:04d}-{global_i:014d}"
        customer_num = rng.randint(1, account_count)
        customer_id = f"SYN-CUST-{customer_num:08d}"
        beneficiary_id = f"SYN-CPTY-{rng.randint(1, account_count):08d}"

        # Keep event time non-decreasing within each shard.
        base_time += timedelta(milliseconds=rng.randint(1, 250))
        event_time = base_time

        scenario = "NORMAL"
        truth_label = "NORMAL"
        reason = "No injected anomaly; synthetic baseline transaction"
        tx_type = rng.choices(TX_TYPES, weights=(45, 12, 14, 22, 7), k=1)[0]
        amount = max(500, int(rng.lognormvariate(9.0, 1.0)))
        device_id = f"SYN-DEV-{rng.randint(1, device_count):08d}"
        channel = rng.choice(CHANNELS)
        location = rng.choice(LOCATIONS)

        if customer_id not in account_last_time:
            seen_customers.append(customer_id)
        prior_device = account_last_device.get(customer_id)
        if prior_device and rng.random() < 0.92:
            device_id = prior_device

        # Sparse, deliberately injected patterns. Ground truth stays out-of-band.
        if rng.random() < fraud_rate:
            pattern = rng.choice(("HIGH_VALUE", "RAPID_REPEAT", "DEVICE_CHANGE", "RAPID_CASH_OUT"))
            truth_label = "SYNTHETIC_SUSPICIOUS"

            if pattern == "HIGH_VALUE":
                scenario = pattern
                amount = rng.randint(8_000_000, 80_000_000)
                reason = "Injected unusually high-value transaction"

            elif pattern == "RAPID_REPEAT":
                scenario = pattern
                if seen_customers:
                    customer_id = rng.choice(seen_customers)
                    previous = account_last_time.get(customer_id, base_time)
                    event_time = max(base_time, previous + timedelta(seconds=rng.randint(1, 8)))
                    base_time = event_time
                    device_id = account_last_device.get(customer_id, device_id)
                amount = rng.randint(150_000, 1_500_000)
                tx_type = "P2P_TRANSFER"
                reason = "Injected rapid repeat transfer pattern for a previously seen synthetic customer"

            elif pattern == "DEVICE_CHANGE":
                scenario = pattern
                if seen_customers:
                    customer_id = rng.choice(seen_customers)
                device_id = f"SYN-ALTDEV-{rng.randint(1, 20_000):08d}"
                amount = rng.randint(100_000, 2_500_000)
                reason = "Injected new device identifier for a previously seen synthetic customer"

            else:
                scenario = pattern
                if customers_with_inflow:
                    customer_id = rng.choice(customers_with_inflow)
                tx_type = "CASH_OUT"
                recent = recent_inflow.get(customer_id)
                if recent:
                    event_time = max(base_time, recent[0] + timedelta(seconds=rng.randint(1, 600)))
                    base_time = event_time
                    amount = min(
                        rng.randint(1_000_000, 12_000_000),
                        max(1_000, int(recent[1] * rng.uniform(0.75, 0.99))),
                    )
                    reason = "Injected cash-out after a recent synthetic inflow"
                else:
                    amount = rng.randint(1_000_000, 12_000_000)
                    reason = "Injected cash-out scenario; no matching prior inflow was available"

        if tx_type in ("CASH_IN", "P2P_TRANSFER"):
            if customer_id not in recent_inflow:
                customers_with_inflow.append(customer_id)
            recent_inflow[customer_id] = (event_time, amount)

        beneficiary_id = f"SYN-CPTY-{rng.randint(1, account_count):08d}"
        tx = {
            "transaction_id": tx_id,
            "event_timestamp": utc_iso(event_time),
            "customer_id": customer_id,
            "counterparty_id": beneficiary_id,
            "amount": amount,
            "currency": "UGX",
            "transaction_type": tx_type,
            "channel": channel,
            "device_id": device_id,
            "location_code": location,
            "status": "COMPLETED",
            "synthetic": True,
        }
        truth = {
            "transaction_id": tx_id,
            "truth_label": truth_label,
            "scenario": scenario,
            "reason": reason,
        }
        account_last_time[customer_id] = event_time
        account_last_device[customer_id] = device_id
        yield tx, truth


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Generate synthetic FraudShield test transactions as JSONL.")
    p.add_argument("--count", type=int, default=100_000, help="Transactions to generate for this shard")
    p.add_argument("--fraud-rate", type=float, default=0.005, help="Share with injected patterns, 0 to 1")
    p.add_argument("--seed", type=int, default=20261115, help="Seed for repeatable synthetic data")
    p.add_argument("--shard-index", type=int, default=0, help="This generator's zero-based shard index")
    p.add_argument("--shard-count", type=int, default=1, help="Total number of independent generator shards")
    p.add_argument("--start-time", default="2026-11-15T00:00:00Z", help="UTC ISO-8601 start time")
    p.add_argument("--transactions-out", default="synthetic_transactions.jsonl")
    p.add_argument("--ground-truth-out", default="synthetic_ground_truth.csv")
    p.add_argument("--progress-every", type=int, default=100_000)
    return p.parse_args()


def main() -> int:
    args = parse_args()
    if args.count < 1:
        print("ERROR: --count must be at least 1", file=sys.stderr)
        return 2
    if not 0 <= args.fraud_rate <= 1:
        print("ERROR: --fraud-rate must be between 0 and 1", file=sys.stderr)
        return 2
    if args.shard_count < 1 or not 0 <= args.shard_index < args.shard_count:
        print("ERROR: require 0 <= shard-index < shard-count and shard-count >= 1", file=sys.stderr)
        return 2
    try:
        start_time = datetime.fromisoformat(args.start_time.replace("Z", "+00:00"))
        if start_time.tzinfo is None:
            raise ValueError("start-time must include a timezone, e.g. Z")
    except ValueError as exc:
        print(f"ERROR: invalid --start-time: {exc}", file=sys.stderr)
        return 2

    tx_path = Path(args.transactions_out)
    truth_path = Path(args.ground_truth_out)
    tx_path.parent.mkdir(parents=True, exist_ok=True)
    truth_path.parent.mkdir(parents=True, exist_ok=True)
    suspicious = 0

    try:
        with tx_path.open("w", encoding="utf-8", buffering=1024 * 1024) as tx_file, \
             truth_path.open("w", encoding="utf-8", newline="", buffering=1024 * 1024) as truth_file:
            writer = csv.DictWriter(truth_file, fieldnames=("transaction_id", "truth_label", "scenario", "reason"))
            writer.writeheader()
            for i, (tx, truth) in enumerate(transaction_stream(
                count=args.count, fraud_rate=args.fraud_rate, seed=args.seed,
                shard_index=args.shard_index, shard_count=args.shard_count,
                start_time=start_time,
            ), start=1):
                tx_file.write(json.dumps(tx, separators=(",", ":")) + "\n")
                writer.writerow(truth)
                suspicious += truth["truth_label"] != "NORMAL"
                if args.progress_every > 0 and i % args.progress_every == 0:
                    print(f"Generated {i:,}/{args.count:,} transactions", file=sys.stderr)
    except OSError as exc:
        print(f"ERROR: file operation failed: {exc}", file=sys.stderr)
        return 1

    print(f"Complete: {args.count:,} synthetic transactions")
    print(f"Injected suspicious patterns: {suspicious:,} ({suspicious / args.count:.3%})")
    print(f"Transactions: {tx_path.resolve()}")
    print(f"Ground truth: {truth_path.resolve()}")
    print("IMPORTANT: Send only the transactions file to FraudShield. Keep ground truth separate for evaluation.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
