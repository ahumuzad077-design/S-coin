from __future__ import annotations

import json

import pytest

from fraudshield_sdk.benchmark import main, nearest_rank_percentile, synthetic_event


def test_nearest_rank_percentiles_use_documented_rank_and_handle_empty_samples():
    assert nearest_rank_percentile([], 95) is None
    assert nearest_rank_percentile([5, 1, 4, 2, 3], 50) == 3.0
    assert nearest_rank_percentile([5, 1, 4, 2, 3], 95) == 5.0
    assert nearest_rank_percentile([1, 2, 3, 4], 99) == 4.0


@pytest.mark.parametrize("percentile", [-1, 101])
def test_nearest_rank_percentiles_reject_out_of_range_percentile(percentile):
    with pytest.raises(ValueError):
        nearest_rank_percentile([1, 2], percentile)


def test_synthetic_event_contains_only_opaque_run_scoped_references():
    first = synthetic_event(1, "abc123def456")
    second = synthetic_event(2, "abc123def456")
    assert first["event_id"] != second["event_id"]
    assert first["subject_ref"] != second["subject_ref"]
    assert first["attributes"]["source_account_ref"] != second["attributes"]["source_account_ref"]
    assert first["attributes"]["beneficiary_ref"] == second["attributes"]["beneficiary_ref"]
    assert all(value.startswith("loadtest-") for key, value in first["attributes"].items() if key.endswith("_ref"))


def test_benchmark_dry_run_never_requires_credentials_or_network(capsys):
    result = main(["--dry-run", "--requests", "3", "--concurrency", "2"])
    captured = capsys.readouterr()
    assert result == 0
    assert "DRY RUN: no HTTP request will be sent." in captured.out
    report = json.loads(captured.out.split("\n", 1)[1])
    assert report["requests"] == 3
    assert report["concurrency"] == 2
    assert report["sample_event"]["event_type"] == "banking.transaction"


def test_benchmark_requires_explicit_write_confirmation(capsys):
    with pytest.raises(SystemExit) as exc:
        main(["--requests", "1"])
    assert exc.value.code == 2
    captured = capsys.readouterr()
    assert "--confirm-synthetic-write" in captured.err
