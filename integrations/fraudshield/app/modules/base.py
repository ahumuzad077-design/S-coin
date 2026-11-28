from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.events import EventType, TenantBoundEvent
from app.core.tenancy import TenantContext


class ModuleKey(StrEnum):
    BANKING = "banking"
    NETWORK = "network"
    TELECOM = "telecom"
    PHISHING = "phishing"
    ENTERPRISE = "enterprise"
    INSURANCE_CLAIMS = "insurance_claims"


class Severity(StrEnum):
    INFO = "info"
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"


class DetectionFinding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str = Field(min_length=2, max_length=80, pattern=r"^[A-Z0-9_]+$")
    severity: Severity
    title: str = Field(min_length=2, max_length=160)
    explanation: str = Field(min_length=2, max_length=1000)
    evidence_refs: tuple[str, ...] = Field(default_factory=tuple, max_length=30)


class DetectionResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    module: ModuleKey
    event_id: str
    detector_version: str = Field(min_length=1, max_length=64)
    evaluated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    priority_score: int = Field(ge=0, le=100)
    severity: Severity
    findings: tuple[DetectionFinding, ...] = Field(default_factory=tuple, max_length=100)
    explanation: str = Field(min_length=2, max_length=2000)
    needs_human_review: bool = True

    @field_validator("evaluated_at")
    @classmethod
    def require_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("evaluated_at must include a timezone")
        return value.astimezone(timezone.utc)


class DetectionModule(Protocol):
    key: ModuleKey
    supported_event_types: frozenset[EventType]
    detector_version: str

    def analyse(
        self, event: TenantBoundEvent, context: TenantContext
    ) -> DetectionResult:
        """Analyse one tenant-bound event without performing external actions."""
