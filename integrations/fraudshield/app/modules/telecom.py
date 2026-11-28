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
class TelecomPolicy:
    """Transparent evaluation thresholds; amounts are in ISO 4217 minor units.

    The initial amount rule is configured for UGX only. Other currencies require an
    explicit reviewed threshold rather than inheriting a guessed conversion.
    """

    high_velocity_per_hour: int = 5
    elevated_velocity_per_hour: int = 3
    otp_requests_per_hour: int = 5
    otp_failures_per_hour: int = 3
    recent_sim_change_hours: int = 24
    recent_recipient_hours: int = 24
    amount_thresholds: tuple[tuple[str, int], ...] = (("UGX", 1_000_000),)


class TelecomDetectionModule:
    """Explainable SIM-swap, OTP and mobile-money decision-support rules."""

    key = ModuleKey.TELECOM
    detector_version = "telecom-rules-0.1.0"
    supported_event_types = frozenset({
        EventType.TELECOM_SIM_CHANGE,
        EventType.TELECOM_OTP_ACTIVITY,
        EventType.TELECOM_MOBILE_MONEY,
        EventType.TELECOM_TOP_UP,
    })

    def __init__(self, policy: TelecomPolicy | None = None) -> None:
        self.policy = policy or TelecomPolicy()
        if min(
            self.policy.high_velocity_per_hour,
            self.policy.otp_requests_per_hour,
            self.policy.otp_failures_per_hour,
            self.policy.recent_sim_change_hours,
            self.policy.recent_recipient_hours,
        ) < 1:
            raise ValueError("telecom policy thresholds must be positive")
        if self.policy.elevated_velocity_per_hour > self.policy.high_velocity_per_hour:
            raise ValueError("elevated velocity threshold cannot exceed high velocity threshold")
        if any(not re.fullmatch(r"[A-Z]{3}", code) or amount < 1 for code, amount in self.policy.amount_thresholds):
            raise ValueError("amount thresholds must use ISO currency codes and positive minor-unit values")

    @staticmethod
    def _integer(attributes: dict, key: str, *, maximum: int = 1_000_000_000) -> int | None:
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
        if score < 25:
            return Severity.LOW
        if score < 50:
            return Severity.MEDIUM
        if score < 80:
            return Severity.HIGH
        return Severity.CRITICAL

    @staticmethod
    def _recent_sim_change(
        event_type: EventType,
        sim_age_hours: int | None,
        policy: TelecomPolicy,
    ) -> bool:
        # A sim_change event is itself direct evidence that the carrier reported a change.
        if event_type == EventType.TELECOM_SIM_CHANGE:
            return True
        return sim_age_hours is not None and sim_age_hours <= policy.recent_sim_change_hours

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
            raise ValueError(f"Telecom module does not support {event.event.event_type.value}")

        event_type = event.event.event_type
        attributes = event.event.attributes
        findings: list[DetectionFinding] = []
        limitations: list[str] = []
        score = 0

        sim_age = self._integer(attributes, "sim_age_hours", maximum=87600)
        recent_sim = self._recent_sim_change(event_type, sim_age, self.policy)
        device_changed = self._boolean(attributes, "device_changed")
        recent_account_reset = self._boolean(attributes, "recent_account_reset")
        otp_requests = self._integer(attributes, "otp_request_count", maximum=10000)
        otp_failures = self._integer(attributes, "otp_failed_count", maximum=10000)
        otp_attempts = self._integer(attributes, "otp_attempt_count", maximum=10000)
        verification_attempts = self._integer(attributes, "verification_attempts_1h", maximum=10000)

        request_count = max(
            [value for value in (otp_requests, otp_attempts, verification_attempts) if value is not None],
            default=None,
        )
        failure_count = otp_failures

        if request_count is not None and request_count >= self.policy.otp_requests_per_hour:
            score += 28
            findings.append(self._finding(
                event,
                code="TEL_OTP_REQUEST_SPIKE",
                severity=Severity.MEDIUM,
                title="High OTP request volume",
                explanation=(
                    f"{request_count} OTP or verification attempts were reported in the supplied "
                    f"window; the configured review threshold is {self.policy.otp_requests_per_hour}."
                ),
            ))

        if failure_count is not None and failure_count >= self.policy.otp_failures_per_hour:
            score += 25
            findings.append(self._finding(
                event,
                code="TEL_OTP_FAILURE_BURST",
                severity=Severity.MEDIUM,
                title="Repeated OTP verification failures",
                explanation=(
                    f"{failure_count} failed OTP attempts were reported; compare the pattern "
                    "with the subscriber's expected recovery and authentication activity."
                ),
            ))

        if recent_sim and request_count is not None and (
            request_count >= self.policy.otp_requests_per_hour
            or (failure_count is not None and failure_count >= self.policy.otp_failures_per_hour)
        ):
            score += 20
            findings.append(self._finding(
                event,
                code="TEL_SIM_CHANGE_OTP_BURST",
                severity=Severity.HIGH,
                title="OTP burst associated with a recent SIM change",
                explanation=(
                    "A carrier-reported SIM change or recent SIM-change context coincides with "
                    "elevated OTP activity. Verify the subscriber-authorised SIM replacement and "
                    "recovery request before escalation."
                ),
            ))

        if recent_sim and recent_account_reset is True and device_changed is True:
            score += 28
            findings.append(self._finding(
                event,
                code="TEL_SIM_CHANGE_ACCOUNT_RECOVERY",
                severity=Severity.HIGH,
                title="SIM change combined with account recovery and device change",
                explanation=(
                    "The event reports a recent SIM change, a recent account reset and a device "
                    "change together. Confirm the recovery request through an approved channel."
                ),
            ))

        velocity = self._integer(attributes, "velocity_1h", maximum=10000)
        amount = self._integer(attributes, "amount_minor")
        currency = self._currency(attributes)
        recipient_age = self._integer(attributes, "recipient_age_hours", maximum=87600)
        new_recipient = self._boolean(attributes, "new_recipient")
        is_new_recipient = new_recipient is True or (
            recipient_age is not None and recipient_age <= self.policy.recent_recipient_hours
        )
        amount_threshold = dict(self.policy.amount_thresholds).get(currency or "")

        if event_type == EventType.TELECOM_MOBILE_MONEY:
            if velocity is not None and velocity >= self.policy.high_velocity_per_hour:
                score += 35
                findings.append(self._finding(
                    event,
                    code="TEL_MOBILE_MONEY_VELOCITY_HIGH",
                    severity=Severity.HIGH,
                    title="High mobile-money transfer velocity",
                    explanation=(
                        f"{velocity} mobile-money transfers were reported in one hour; "
                        f"the configured review threshold is {self.policy.high_velocity_per_hour}."
                    ),
                ))
            elif velocity is not None and velocity >= self.policy.elevated_velocity_per_hour:
                score += 15
                findings.append(self._finding(
                    event,
                    code="TEL_MOBILE_MONEY_VELOCITY_ELEVATED",
                    severity=Severity.LOW,
                    title="Elevated mobile-money transfer velocity",
                    explanation=(
                        "Transfer velocity is above the elevated review threshold. "
                        "Compare it with the account's permitted operating pattern."
                    ),
                ))

            if is_new_recipient and amount is not None and amount_threshold is not None and amount >= amount_threshold:
                score += 35
                findings.append(self._finding(
                    event,
                    code="TEL_NEW_RECIPIENT_HIGH_VALUE",
                    severity=Severity.HIGH,
                    title="New recipient combined with a high-value mobile-money transfer",
                    explanation=(
                        f"A new or recently introduced recipient and an amount at or above "
                        f"the configured {currency} threshold ({amount_threshold} minor units) "
                        "were reported together."
                    ),
                ))
            elif is_new_recipient and (amount_threshold is None or amount is None):
                limitations.append("a currency-specific mobile-money amount threshold could not be applied")

            if recent_sim and amount is not None and amount > 0 and (
                (velocity is not None and velocity >= self.policy.elevated_velocity_per_hour)
                or is_new_recipient
                or device_changed is True
            ):
                score += 30
                findings.append(self._finding(
                    event,
                    code="TEL_RECENT_SIM_CHANGE_MOBILE_MONEY",
                    severity=Severity.HIGH,
                    title="Mobile-money activity follows a recent SIM change",
                    explanation=(
                        "A positive-value mobile-money event is associated with a recent SIM "
                        "change and at least one additional activity signal. Confirm the SIM "
                        "replacement and transfer context with the authorised institution."
                    ),
                ))

        if event_type == EventType.TELECOM_TOP_UP:
            if velocity is not None and velocity >= self.policy.high_velocity_per_hour:
                score += 25
                findings.append(self._finding(
                    event,
                    code="TEL_TOPUP_VELOCITY_HIGH",
                    severity=Severity.MEDIUM,
                    title="High airtime or wallet top-up velocity",
                    explanation=(
                        f"{velocity} top-up events were reported in one hour; "
                        f"the configured review threshold is {self.policy.high_velocity_per_hour}."
                    ),
                ))
            elif velocity is not None and velocity >= self.policy.elevated_velocity_per_hour:
                score += 12
                findings.append(self._finding(
                    event,
                    code="TEL_TOPUP_VELOCITY_ELEVATED",
                    severity=Severity.LOW,
                    title="Elevated airtime or wallet top-up velocity",
                    explanation="Top-up velocity is above the configured elevated review threshold.",
                ))

            if recent_sim and device_changed is True and amount is not None and amount > 0:
                score += 30
                findings.append(self._finding(
                    event,
                    code="TEL_RECENT_SIM_CHANGE_TOPUP",
                    severity=Severity.HIGH,
                    title="Top-up activity follows a recent SIM and device change",
                    explanation=(
                        "A positive-value top-up event is associated with a recent SIM change "
                        "and device change. Check the source records and subscriber context."
                    ),
                ))

            if is_new_recipient and amount is not None and amount_threshold is not None and amount >= amount_threshold:
                score += 25
                findings.append(self._finding(
                    event,
                    code="TEL_TOPUP_NEW_RECIPIENT_HIGH_VALUE",
                    severity=Severity.MEDIUM,
                    title="High-value top-up involving a new recipient",
                    explanation=(
                        f"The top-up references a new or recently introduced recipient and "
                        f"meets the configured {currency} threshold ({amount_threshold} minor units)."
                    ),
                ))

        if event_type in {EventType.TELECOM_SIM_CHANGE, EventType.TELECOM_OTP_ACTIVITY}:
            if not recent_sim and sim_age is None:
                limitations.append("SIM-change timing was not supplied for this OTP event")
            if request_count is None:
                limitations.append("OTP request/attempt count was not supplied")
            if failure_count is None:
                limitations.append("OTP failure count was not supplied")

        if event_type in {EventType.TELECOM_MOBILE_MONEY, EventType.TELECOM_TOP_UP}:
            if velocity is None:
                limitations.append("transaction velocity was not supplied")
            if amount is not None and amount_threshold is None:
                limitations.append("no reviewed amount threshold is configured for this currency")

        score = min(score, 100)
        severity = self._severity(score)
        explanation = (
            f"Telecom rules {self.detector_version} assigned an operational priority score "
            f"of {score}/100 ({severity.value}). This is a triage signal, not a probability "
            "or finding of fraud. Review the evidence and source context before taking action."
        )
        if limitations:
            explanation += " Limitations: " + "; ".join(dict.fromkeys(limitations)) + "."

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
