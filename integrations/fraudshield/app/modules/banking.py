from __future__ import annotations

import re
from dataclasses import dataclass

from app.core.events import EventType, TenantBoundEvent
from app.core.tenancy import (
    Permission,
    TenantContext,
    TenantContextError,
    require_permission,
)
from app.modules.base import DetectionFinding, DetectionResult, ModuleKey, Severity


@dataclass(frozen=True, slots=True)
class BankingPolicy:
    """Immutable, operator-configured thresholds for the first Uganda banking demo.

    Amount thresholds use the source currency's smallest ISO 4217 unit. UGX has
    zero minor-unit decimal places, so 2,500,000 means UGX 2,500,000. A currency
    without an explicit threshold is not assessed by the amount rule.
    """

    amount_thresholds: tuple[tuple[str, int], ...] = (("UGX", 2_500_000),)
    high_velocity_per_hour: int = 5
    moderate_velocity_per_hour: int = 3
    failed_login_threshold: int = 4
    recent_password_reset_hours: int = 2

    def __post_init__(self) -> None:
        currencies = [currency for currency, _ in self.amount_thresholds]
        if len(currencies) != len(set(currencies)):
            raise ValueError("amount_thresholds must not contain duplicate currencies")
        for currency, threshold in self.amount_thresholds:
            if not re.fullmatch(r"[A-Z]{3}", currency):
                raise ValueError("amount threshold currency must be an uppercase ISO-style code")
            if type(threshold) is not int or threshold <= 0:
                raise ValueError("amount thresholds must be positive integers")
        for name in (
            "high_velocity_per_hour",
            "moderate_velocity_per_hour",
            "failed_login_threshold",
            "recent_password_reset_hours",
        ):
            value = getattr(self, name)
            if type(value) is not int or value <= 0:
                raise ValueError(f"{name} must be a positive integer")
        if self.moderate_velocity_per_hour >= self.high_velocity_per_hour:
            raise ValueError("moderate velocity threshold must be lower than high velocity threshold")


class BankingDetectionModule:
    """Explainable, rules-first banking triage for synthetic or authorised events.

    This module produces an operational priority score, never a fraud probability.
    It does not block payments, freeze accounts, contact customers or make a
    determination that a customer has committed fraud. Every result requires
    qualified human review.
    """

    key = ModuleKey.BANKING
    supported_event_types = frozenset(
        {EventType.BANKING_TRANSACTION, EventType.BANKING_ACCOUNT_ACTIVITY}
    )
    detector_version = "banking-rules-0.1.0"

    def __init__(self, policy: BankingPolicy | None = None) -> None:
        self.policy = policy or BankingPolicy()

    @staticmethod
    def _integer(attributes: dict, key: str, *, maximum: int = 1_000_000_000_000) -> int | None:
        value = attributes.get(key)
        if type(value) is not int or not 0 <= value <= maximum:
            return None
        return value

    @staticmethod
    def _boolean(attributes: dict, key: str) -> bool | None:
        value = attributes.get(key)
        return value if type(value) is bool else None

    @staticmethod
    def _currency(attributes: dict) -> str | None:
        value = attributes.get("currency")
        if not isinstance(value, str) or not re.fullmatch(r"[A-Z]{3}", value):
            return None
        return value

    @staticmethod
    def _severity(score: int) -> Severity:
        if score == 0:
            return Severity.INFO
        if score < 30:
            return Severity.LOW
        if score < 60:
            return Severity.MEDIUM
        if score < 80:
            return Severity.HIGH
        return Severity.CRITICAL

    def _finding(
        self,
        event: TenantBoundEvent,
        *,
        code: str,
        severity: Severity,
        title: str,
        explanation: str,
    ) -> DetectionFinding:
        return DetectionFinding(
            code=code,
            severity=severity,
            title=title,
            explanation=explanation,
            evidence_refs=(f"event:{event.event.event_id}",),
        )

    def analyse(self, event: TenantBoundEvent, context: TenantContext) -> DetectionResult:
        trusted = require_permission(Permission.EVENT_ANALYSE, context)
        if event.tenant_id != trusted.tenant_id:
            raise TenantContextError("Event tenant does not match authenticated tenant context")
        if event.event.event_type not in self.supported_event_types:
            raise ValueError(
                f"Banking module does not support {event.event.event_type.value}"
            )

        attributes = event.event.attributes
        findings: list[DetectionFinding] = []
        limitations: list[str] = []
        score = 0

        if event.event.event_type == EventType.BANKING_TRANSACTION:
            score, limitations = self._analyse_transaction(event, attributes, findings)
        else:
            score, limitations = self._analyse_account_activity(event, attributes, findings)

        score = min(score, 100)
        severity = self._severity(score)
        explanation = (
            f"Banking rules {self.detector_version} assigned an operational priority "
            f"score of {score}/100 ({severity.value}). This is a triage signal, not a "
            "probability or finding of fraud. Review the listed evidence and source "
            "context before taking action."
        )
        if limitations:
            explanation += " Limitations: " + "; ".join(limitations) + "."

        return DetectionResult(
            module=self.key,
            event_id=str(event.event.event_id),
            detector_version=self.detector_version,
            priority_score=score,
            severity=severity,
            findings=tuple(findings),
            explanation=explanation,
            needs_human_review=True,
        )

    def _analyse_transaction(
        self,
        event: TenantBoundEvent,
        attributes: dict,
        findings: list[DetectionFinding],
    ) -> tuple[int, list[str]]:
        score = 0
        limitations: list[str] = []
        velocity = self._integer(attributes, "velocity_1h", maximum=1000)
        if velocity is None:
            velocity = self._integer(attributes, "velocity", maximum=1000)
        new_beneficiary = self._boolean(attributes, "new_beneficiary")
        device_shared = self._boolean(attributes, "device_shared")
        geo_mismatch = self._boolean(attributes, "geo_mismatch")
        amount = self._integer(attributes, "amount_minor")
        currency = self._currency(attributes)

        if velocity is not None and velocity >= self.policy.high_velocity_per_hour:
            score += 20
            findings.append(self._finding(
                event,
                code="BANK_TXN_VELOCITY_HIGH",
                severity=Severity.MEDIUM,
                title="High transaction velocity",
                explanation=(
                    f"{velocity} transactions were reported in the one-hour window; "
                    f"the configured review threshold is {self.policy.high_velocity_per_hour}."
                ),
            ))
        elif velocity is not None and velocity >= self.policy.moderate_velocity_per_hour:
            score += 8
            findings.append(self._finding(
                event,
                code="BANK_TXN_VELOCITY_ELEVATED",
                severity=Severity.LOW,
                title="Elevated transaction velocity",
                explanation=(
                    f"{velocity} transactions were reported in the one-hour window; "
                    "compare with the customer's approved activity baseline."
                ),
            ))
        else:
            limitations.append("transaction velocity was unavailable or below the configured threshold")

        if new_beneficiary is True:
            threshold = dict(self.policy.amount_thresholds).get(currency or "")
            if amount is not None and threshold is not None and amount >= threshold:
                score += 30
                findings.append(self._finding(
                    event,
                    code="BANK_TXN_NEW_BENEFICIARY_HIGH_AMOUNT",
                    severity=Severity.HIGH,
                    title="New beneficiary combined with a high-value transfer",
                    explanation=(
                        f"A new beneficiary and an amount at or above the configured "
                        f"{currency} review threshold ({threshold}) occurred together."
                    ),
                ))
            else:
                score += 8
                findings.append(self._finding(
                    event,
                    code="BANK_TXN_NEW_BENEFICIARY",
                    severity=Severity.LOW,
                    title="New beneficiary",
                    explanation=(
                        "The beneficiary is new in the supplied history. This signal "
                        "alone is not evidence of fraud."
                    ),
                ))
                if amount is None or threshold is None:
                    limitations.append(
                        "a configured currency amount threshold could not be applied"
                    )
        elif new_beneficiary is None:
            limitations.append("new-beneficiary context was not supplied")

        if device_shared is True:
            score += 12
            findings.append(self._finding(
                event,
                code="BANK_TXN_SHARED_DEVICE_SIGNAL",
                severity=Severity.LOW,
                title="Device reference appears across profiles",
                explanation=(
                    "The supplied device reference is shared across profiles. "
                    "Check whether this is expected for a household, agent or shared device."
                ),
            ))
        elif device_shared is None:
            limitations.append("device-sharing context was not supplied")

        if geo_mismatch is True:
            score += 8
            findings.append(self._finding(
                event,
                code="BANK_TXN_CONTEXT_MISMATCH",
                severity=Severity.LOW,
                title="Transaction context differs from the supplied baseline",
                explanation=(
                    "The source reported a location/context mismatch. Validate source "
                    "quality and customer context; this signal is not conclusive on its own."
                ),
            ))
        elif geo_mismatch is None:
            limitations.append("location/context comparison was not supplied")

        if (
            new_beneficiary is True
            and device_shared is True
            and velocity is not None
            and velocity >= self.policy.moderate_velocity_per_hour
        ):
            score += 15
            findings.append(self._finding(
                event,
                code="BANK_TXN_COMBINED_RISK_SIGNALS",
                severity=Severity.HIGH,
                title="Multiple transaction risk signals occur together",
                explanation=(
                    "A new beneficiary, shared-device signal and elevated transaction "
                    "velocity were reported together; investigate their relationship."
                ),
            ))

        return score, limitations

    def _analyse_account_activity(
        self,
        event: TenantBoundEvent,
        attributes: dict,
        findings: list[DetectionFinding],
    ) -> tuple[int, list[str]]:
        score = 0
        limitations: list[str] = []
        failed_logins = self._integer(attributes, "login_failed_count", maximum=1000)
        new_device = self._boolean(attributes, "new_device")
        geo_mismatch = self._boolean(attributes, "geo_mismatch")
        reset_age = self._integer(attributes, "password_reset_age_hours", maximum=87600)
        privileged_action = self._boolean(attributes, "privileged_action")

        if (
            failed_logins is not None
            and failed_logins >= self.policy.failed_login_threshold
            and new_device is True
        ):
            score += 35
            findings.append(self._finding(
                event,
                code="BANK_AUTH_FAILED_LOGINS_NEW_DEVICE",
                severity=Severity.HIGH,
                title="Repeated failed logins followed by a new device",
                explanation=(
                    f"{failed_logins} failed logins and a new-device signal were reported "
                    "together; review authentication and session evidence."
                ),
            ))
        elif failed_logins is not None and failed_logins >= self.policy.failed_login_threshold:
            score += 8
            findings.append(self._finding(
                event,
                code="BANK_AUTH_FAILED_LOGINS",
                severity=Severity.LOW,
                title="Repeated failed login attempts",
                explanation=(
                    f"{failed_logins} failed logins were reported. Verify whether this "
                    "reflects user error, automation or another cause."
                ),
            ))
        else:
            limitations.append("failed-login count was unavailable or below the configured threshold")

        if (
            reset_age is not None
            and reset_age <= self.policy.recent_password_reset_hours
            and privileged_action is True
        ):
            score += 30
            findings.append(self._finding(
                event,
                code="BANK_AUTH_RECENT_RESET_PRIVILEGED_ACTION",
                severity=Severity.HIGH,
                title="Privileged action shortly after password reset",
                explanation=(
                    f"A privileged action followed a password reset within "
                    f"{self.policy.recent_password_reset_hours} hours; verify the user "
                    "and authentication context."
                ),
            ))
        elif reset_age is None or privileged_action is None:
            limitations.append("password-reset age or privileged-action context was unavailable")

        if new_device is True and geo_mismatch is True:
            score += 20
            findings.append(self._finding(
                event,
                code="BANK_AUTH_NEW_DEVICE_CONTEXT_MISMATCH",
                severity=Severity.MEDIUM,
                title="New device with an unusual context",
                explanation=(
                    "The source reported both a new device and a context mismatch. "
                    "Validate device, location and session telemetry before escalation."
                ),
            ))
        elif new_device is None or geo_mismatch is None:
            limitations.append("device or location/context signals were unavailable")

        return score, limitations
