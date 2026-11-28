from __future__ import annotations

from math import ceil
from collections.abc import Sequence

from pydantic import BaseModel, ConfigDict, Field


class BinaryClassificationMetrics(BaseModel):
    """Metrics for a labelled evaluation set; never infer them from unlabelled records."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    true_positive: int = Field(ge=0)
    true_negative: int = Field(ge=0)
    false_positive: int = Field(ge=0)
    false_negative: int = Field(ge=0)
    precision: float = Field(ge=0.0, le=1.0)
    recall: float = Field(ge=0.0, le=1.0)
    f1: float = Field(ge=0.0, le=1.0)
    accuracy: float = Field(ge=0.0, le=1.0)
    false_positive_rate: float = Field(ge=0.0, le=1.0)
    false_negative_rate: float = Field(ge=0.0, le=1.0)
    sample_count: int = Field(ge=1)


def binary_classification_metrics(
    actual: Sequence[bool | int],
    predicted: Sequence[bool | int],
) -> BinaryClassificationMetrics:
    """Calculate metrics against independently reviewed labels (1 = positive/fraud)."""

    if not actual or len(actual) != len(predicted):
        raise ValueError("actual and predicted must be non-empty and have equal length")

    def normalise(value: bool | int) -> int:
        if isinstance(value, bool):
            return int(value)
        if isinstance(value, int) and value in (0, 1):
            return value
        raise ValueError("labels must be booleans or integer 0/1 values")

    pairs = [(normalise(a), normalise(p)) for a, p in zip(actual, predicted, strict=True)]
    tp = sum(a == 1 and p == 1 for a, p in pairs)
    tn = sum(a == 0 and p == 0 for a, p in pairs)
    fp = sum(a == 0 and p == 1 for a, p in pairs)
    fn = sum(a == 1 and p == 0 for a, p in pairs)
    positives = tp + fn
    negatives = tn + fp
    precision = tp / (tp + fp) if tp + fp else 0.0
    recall = tp / positives if positives else 0.0
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0
    total = len(pairs)
    return BinaryClassificationMetrics(
        true_positive=tp,
        true_negative=tn,
        false_positive=fp,
        false_negative=fn,
        precision=precision,
        recall=recall,
        f1=f1,
        accuracy=(tp + tn) / total,
        false_positive_rate=fp / negatives if negatives else 0.0,
        false_negative_rate=fn / positives if positives else 0.0,
        sample_count=total,
    )


def latency_percentiles(latencies_ms: Sequence[float]) -> dict[str, float]:
    """Return p50/p95/p99 latency from measured non-negative samples."""

    if not latencies_ms:
        raise ValueError("latencies_ms must contain at least one sample")
    values = sorted(float(value) for value in latencies_ms)
    if any(value < 0 or value != value or value in (float("inf"), float("-inf")) for value in values):
        raise ValueError("latency samples must be finite and non-negative")

    def percentile(fraction: float) -> float:
        index = max(0, ceil(fraction * len(values)) - 1)
        return round(values[index], 3)

    return {
        "sample_count": float(len(values)),
        "p50_ms": percentile(0.50),
        "p95_ms": percentile(0.95),
        "p99_ms": percentile(0.99),
        "max_ms": round(values[-1], 3),
    }
