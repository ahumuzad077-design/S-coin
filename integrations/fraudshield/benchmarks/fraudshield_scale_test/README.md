# FraudShield synthetic transaction scale-test tools

**Status:** synthetic-data tooling and a scale-test plan. This is not a claim that the current FraudShield prototype can ingest the listed rates.

## What this folder provides

- A Python standard-library generator for fictional transaction events in JSONL.
- A separate CSV ground-truth file for evaluating injected scenarios.
- Repeatable seeds and independent shard identifiers for parallel data generation.
- A staged throughput test plan and a checklist of measurements.

The generator creates a generic reference schema. It does **not** connect to FraudShield automatically because the current application's actual input contract and ingestion mode must be confirmed first. Map the generated fields to that contract before sending any records to the application.

## Requirements

- Python 3.10+
- No third-party Python packages

## Quick start

Run from the repository root:

```bash
python benchmarks/fraudshield_scale_test/generate_synthetic_transactions.py \
  --count 100000 \
  --fraud-rate 0.005 \
  --transactions-out test-output/transactions.jsonl \
  --ground-truth-out test-output/ground_truth.csv
```

This writes 100,000 synthetic transaction records and a separate label file. The configured fraud rate is an injection rate for test scenarios, **not** an estimate of real-world fraud prevalence. Actual injected counts vary because selection is random; the seed makes a run repeatable.

Only send the transaction JSONL to the scoring path. **Never send the ground-truth labels to FraudShield's scoring path.** Doing so would leak evaluation answers into the test.

## Parallel / sharded generation

Run separate processes or machines with the same `--shard-count` and distinct `--shard-index` values. For four shards, each generating 1,000,000 records:

```bash
for i in 0 1 2 3; do
  python benchmarks/fraudshield_scale_test/generate_synthetic_transactions.py \
    --count 1000000 \
    --shard-count 4 \
    --shard-index "$i" \
    --transactions-out "test-output/transactions-$i.jsonl" \
    --ground-truth-out "test-output/ground-truth-$i.csv" &
done
wait
```

The example generates four million records in total. This is parallel file generation, **not** a claim that FraudShield can ingest four million records at any particular rate.

## Synthetic scenarios

The generator injects labelled examples such as unusually high-value transfers, rapid repeat transfers, device changes, and cash-outs shortly after synthetic inflows. The labels and explanatory reasons are written only to the separate CSV file.

These are test scenarios, not proof of fraud. Tune the scenarios and expected outcomes with fraud-domain specialists before using them for formal model evaluation.

## Staged load-test targets

Begin with functional and correctness tests. Increase the offered rate only after the previous stage is stable.

| Stage | Target transactions/second | Approx. transactions/hour |
|---|---:|---:|
| 1 | 10 | 36,000 |
| 2 | 100 | 360,000 |
| 3 | 1,000 | 3.6 million |
| 4 | 10,000 | 36 million |
| 5 | 100,000 | 360 million |
| 6 | 500,000 | 1.8 billion |
| 7 | 1,000,000 | 3.6 billion |
| Long-term engineering target | 2,777,778 | 10 billion |

The long-term target is an average rate of 10,000,000,000 / 3,600 = approximately 2,777,778 transactions per second. It is an **aspirational engineering target**, not current capacity. Reaching it would require a distributed, partitioned ingestion and processing architecture, coordinated multi-machine load generators, and significant infrastructure.

This generator writes files; it is not a high-rate streaming load injector. A separate load-test client and a monitored test environment are required to measure the application's actual sustainable rate.

## Metrics to record

- Offered and accepted transactions per second
- End-to-end and scoring latency (p50, p95, p99)
- Error, timeout, retry and dropped-event rates
- Queue depth, consumer lag and recovery after bursts
- CPU, memory, network, disk and database utilisation
- Detection precision, recall and false-positive rate against the separate ground truth
- Correctness of explanations, review records and event ordering

Do not treat ingestion throughput alone as successful fraud detection. Measure both system performance and detection quality.

## Safety and product boundary

The available FraudShield project materials describe an early-stage prototype using synthetic records, deterministic indicators and human-led review. They do not establish production readiness, distributed streaming capability, an independently validated detection model, institutional integration, or a production service-level agreement.

Use synthetic data for this work. Do not upload real customer data, credentials, or confidential financial-institution information. Any later institutional data access or integration requires written authorisation and the institution's security, privacy, legal and technical approvals.

## Generated files

Generated JSONL and CSV outputs are intentionally excluded from Git by this folder's `.gitignore`. Generate them locally as needed; keep transaction events and evaluation labels separate.
