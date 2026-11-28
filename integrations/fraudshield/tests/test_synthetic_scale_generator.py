from __future__ import annotations

import importlib.util
from datetime import datetime, timezone
from pathlib import Path

MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "benchmarks"
    / "fraudshield_scale_test"
    / "generate_synthetic_transactions.py"
)
SPEC = importlib.util.spec_from_file_location("fraudshield_scale_generator", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
GENERATOR = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(GENERATOR)


def _generate(*, count: int, seed: int = 42, shard_index: int = 0, shard_count: int = 1):
    return list(
        GENERATOR.transaction_stream(
            count=count,
            fraud_rate=0.25,
            seed=seed,
            shard_index=shard_index,
            shard_count=shard_count,
            start_time=datetime(2026, 11, 15, tzinfo=timezone.utc),
        )
    )


def test_generator_is_deterministic_and_keeps_ground_truth_separate():
    first = _generate(count=250, seed=77)
    second = _generate(count=250, seed=77)

    assert first == second
    assert len(first) == 250

    for transaction, truth in first:
        assert transaction["synthetic"] is True
        assert transaction["currency"] == "UGX"
        assert truth["transaction_id"] == transaction["transaction_id"]
        assert "truth_label" not in transaction
        assert "scenario" not in transaction
        assert "reason" not in transaction


def test_shards_produce_disjoint_transaction_ids():
    shard_a = _generate(count=100, seed=11, shard_index=0, shard_count=2)
    shard_b = _generate(count=100, seed=11, shard_index=1, shard_count=2)

    ids_a = {transaction["transaction_id"] for transaction, _ in shard_a}
    ids_b = {transaction["transaction_id"] for transaction, _ in shard_b}

    assert len(ids_a) == 100
    assert len(ids_b) == 100
    assert ids_a.isdisjoint(ids_b)


def test_event_timestamps_are_non_decreasing_within_a_shard():
    rows = _generate(count=500, seed=101)
    timestamps = [transaction["event_timestamp"] for transaction, _ in rows]
    assert timestamps == sorted(timestamps)


def test_suspicious_scenarios_are_labelled_only_in_ground_truth():
    rows = _generate(count=2_000, seed=2026)
    suspicious = [
        (transaction, truth)
        for transaction, truth in rows
        if truth["truth_label"] == "SYNTHETIC_SUSPICIOUS"
    ]

    assert suspicious
    assert all(truth["scenario"] != "NORMAL" for _, truth in suspicious)
    assert all(transaction["synthetic"] is True for transaction, _ in suspicious)
