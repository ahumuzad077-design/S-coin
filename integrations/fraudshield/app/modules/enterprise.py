from __future__ import annotations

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
class EnterprisePolicy:
    """Transparent evaluation thresholds; not calibrated production controls."""

    new_vendor_age_days: int = 30
    duplicate_invoice_min_count: int = 2
    failed_login_review_threshold: int = 5

    def __post_init__(self) -> None:
        if min(
            self.new_vendor_age_days,
            self.duplicate_invoice_min_count,
            self.failed_login_review_threshold,
        ) < 1:
            raise ValueError("enterprise policy thresholds must be positive")


class EnterpriseDetectionModule:
    """Explainable BEC, vendor-change and invoice-risk triage."""

    key = ModuleKey.ENTERPRISE
    detector_version = "enterprise-rules-0.1.0"
    supported_event_types = frozenset({
        EventType.ENTERPRISE_INVOICE_CHANGE,
        EventType.ENTERPRISE_IDENTITY_ACTIVITY,
        EventType.ENTERPRISE_VENDOR_CHANGE_REQUESTED,
        EventType.ENTERPRISE_PAYMENT_INSTRUCTION_CHANGED,
        EventType.ENTERPRISE_EMPLOYEE_REPORTED_THREAT,
    })

    def __init__(self, policy: EnterprisePolicy | None = None) -> None:
        self.policy = policy or EnterprisePolicy()

    @staticmethod
    def _integer(attributes: dict, key: str, maximum: int = 1_000_000) -> int | None:
        value = attributes.get(key)
        return value if type(value) is int and 0 <= value <= maximum else None

    @staticmethod
    def _boolean(attributes: dict, key: str) -> bool | None:
        value = attributes.get(key)
        return value if type(value) is bool else None

    @staticmethod
    def _text(attributes: dict, key: str, allowed: frozenset[str]) -> str | None:
        value = attributes.get(key)
        if not isinstance(value, str):
            return None
        clean = value.strip().lower()
        return clean if clean in allowed else None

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
    def _finding(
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
            raise ValueError(f"Enterprise module does not support {event.event.event_type.value}")

        event_type = event.event.event_type
        attrs = event.event.attributes
        score = 0
        findings: list[DetectionFinding] = []
        limitations: list[str] = [
            "Signals use only caller-supplied minimised event attributes.",
            "Rules are deterministic evaluation heuristics, not calibrated fraud probabilities.",
            "No vendor record, sender identity, invoice document or payment instruction is independently verified.",
        ]

        def add(
            points: int,
            *,
            code: str,
            severity: Severity,
            title: str,
            explanation: str,
        ) -> None:
            nonlocal score
            score += points
            findings.append(self._finding(
                event,
                code=code,
                severity=severity,
                title=title,
                explanation=explanation,
            ))

        vendor_age = self._integer(attrs, "vendor_age_days", maximum=36500)
        new_vendor = self._boolean(attrs, "new_vendor") is True or (
            vendor_age is not None and vendor_age <= self.policy.new_vendor_age_days
        ) or self._boolean(attrs, "previously_approved_vendor") is False
        bank_detail_changed = self._boolean(attrs, "bank_detail_changed") is True
        payee_changed = self._boolean(attrs, "payee_changed") is True
        contact_changed = self._boolean(attrs, "vendor_contact_changed") is True
        approval_changed = self._boolean(attrs, "approval_chain_changed") is True
        verification = self._boolean(attrs, "out_of_band_verification")
        supplier_match = self._boolean(attrs, "supplier_domain_match")
        sender_mismatch = self._boolean(attrs, "sender_domain_mismatch") is True
        urgency = self._boolean(attrs, "urgency_language") is True
        due_days = self._integer(attrs, "payment_due_days", maximum=3650)
        verification_missing = verification is False and (bank_detail_changed or payee_changed)

        if event_type in {
            EventType.ENTERPRISE_INVOICE_CHANGE,
            EventType.ENTERPRISE_VENDOR_CHANGE_REQUESTED,
            EventType.ENTERPRISE_PAYMENT_INSTRUCTION_CHANGED,
        }:
            if bank_detail_changed:
                add(
                    50, code="ENT_BANK_DETAIL_CHANGE", severity=Severity.HIGH,
                    title="Vendor bank or payment details changed",
                    explanation=(
                        "The supplied event reports a change to vendor bank details. Confirm the "
                        "change with a trusted, previously registered contact before any payment."
                    ),
                )
            if payee_changed:
                add(
                    25, code="ENT_PAYEE_CHANGE", severity=Severity.HIGH,
                    title="Payment payee details changed",
                    explanation=(
                        "The supplied event reports a change to the named payee or payment "
                        "destination. Verify the instruction using an independent channel."
                    ),
                )
            if new_vendor:
                add(
                    20, code="ENT_NEW_OR_UNAPPROVED_VENDOR", severity=Severity.MEDIUM,
                    title="New or previously unapproved vendor",
                    explanation=(
                        "The vendor is reported as new, recently added or not previously approved. "
                        "Confirm vendor onboarding and the business purpose."
                    ),
                )
            if contact_changed:
                add(
                    15, code="ENT_VENDOR_CONTACT_CHANGE", severity=Severity.MEDIUM,
                    title="Vendor contact details changed",
                    explanation=(
                        "The event reports a supplier contact change. Verify the request against "
                        "a known contact record rather than relying on the change request itself."
                    ),
                )
            if supplier_match is False:
                add(
                    25, code="ENT_SUPPLIER_DOMAIN_MISMATCH", severity=Severity.HIGH,
                    title="Supplier communication domain mismatch",
                    explanation=(
                        "The upstream source reports that the supplier communication domain did "
                        "not match the tenant's approved supplier-domain record."
                    ),
                )
            if sender_mismatch:
                add(
                    25, code="ENT_REQUEST_SENDER_MISMATCH", severity=Severity.HIGH,
                    title="Payment or vendor request sender mismatch",
                    explanation=(
                        "The upstream source reports a sender identity or domain mismatch on the "
                        "vendor/payment request. Verify through an independent contact channel."
                    ),
                )
            if verification_missing:
                add(
                    20, code="ENT_NO_OUT_OF_BAND_VERIFICATION", severity=Severity.HIGH,
                    title="Independent verification not recorded",
                    explanation=(
                        "A payee or bank-detail change is reported without a completed out-of-band "
                        "verification signal. Do not treat email or the change request itself as proof."
                    ),
                )
            if approval_changed:
                add(
                    20, code="ENT_APPROVAL_CHAIN_CHANGED", severity=Severity.MEDIUM,
                    title="Payment approval chain changed",
                    explanation=(
                        "The event reports a change to the approval chain around a vendor or "
                        "payment instruction. Confirm the change was authorised under policy."
                    ),
                )
            if urgency and (due_days is None or due_days <= 1):
                add(
                    10, code="ENT_URGENT_PAYMENT_PRESSURE", severity=Severity.LOW,
                    title="Urgent payment pressure",
                    explanation=(
                        "Urgency language is reported together with a payment deadline of one day "
                        "or less, or no verified due-day value."
                    ),
                )

        if event_type == EventType.ENTERPRISE_INVOICE_CHANGE:
            duplicate_count = self._integer(attrs, "duplicate_invoice_count", maximum=10000)
            if duplicate_count is not None and duplicate_count >= self.policy.duplicate_invoice_min_count:
                add(
                    30, code="ENT_POSSIBLE_DUPLICATE_INVOICE", severity=Severity.HIGH,
                    title="Possible duplicate invoice",
                    explanation=(
                        f"The upstream event reports {duplicate_count} matching invoice "
                        f"occurrences; the configured review threshold is "
                        f"{self.policy.duplicate_invoice_min_count}. Compare invoice references, "
                        "amounts and prior payments."
                    ),
                )

        if event_type == EventType.ENTERPRISE_IDENTITY_ACTIVITY:
            failed_logins = self._integer(attrs, "failed_login_count", maximum=10000)
            if failed_logins is not None and failed_logins >= self.policy.failed_login_review_threshold:
                add(
                    18, code="ENT_IDENTITY_FAILED_LOGIN_BURST", severity=Severity.MEDIUM,
                    title="Repeated failed sign-in activity",
                    explanation=(
                        f"{failed_logins} failed sign-in attempts were reported; the review "
                        f"threshold is {self.policy.failed_login_review_threshold}."
                    ),
                )
            if self._boolean(attrs, "new_device") is True:
                add(
                    15, code="ENT_IDENTITY_NEW_DEVICE", severity=Severity.MEDIUM,
                    title="New device observed",
                    explanation="The supplied identity event reports a device not previously associated with the account.",
                )
            mfa_result = self._text(attrs, "mfa_result", frozenset({"success", "failed", "denied", "unknown"}))
            if mfa_result in {"failed", "denied"}:
                add(
                    20, code="ENT_IDENTITY_MFA_FAILURE", severity=Severity.HIGH,
                    title="Multi-factor verification failed",
                    explanation="The upstream identity event reports a failed or denied multi-factor check.",
                )
            if self._boolean(attrs, "role_change") is True:
                add(
                    20, code="ENT_PRIVILEGE_ROLE_CHANGE", severity=Severity.HIGH,
                    title="User role changed",
                    explanation="A role change was reported; verify the change request and authorising administrator.",
                )
            if self._boolean(attrs, "privileged_access") is True:
                add(
                    25, code="ENT_PRIVILEGED_ACCESS", severity=Severity.HIGH,
                    title="Privileged access activity",
                    explanation="The event reports privileged access and should be checked against an approved change or support request.",
                )
            if sender_mismatch:
                add(
                    25, code="ENT_IDENTITY_SENDER_MISMATCH", severity=Severity.HIGH,
                    title="Identity request sender mismatch",
                    explanation="The identity event reports a sender/domain mismatch; verify the request through a trusted channel.",
                )
            if self._boolean(attrs, "credential_request") is True:
                add(
                    30, code="ENT_CREDENTIAL_REQUEST", severity=Severity.CRITICAL,
                    title="Credential request reported",
                    explanation="The event reports a request for credentials; never disclose passwords, PINs or one-time codes in response.",
                )

        if event_type == EventType.ENTERPRISE_EMPLOYEE_REPORTED_THREAT:
            category = self._text(
                attrs, "report_category",
                frozenset({"bec", "phishing", "invoice_change", "vendor_impersonation", "credential_harvest", "other"}),
            )
            channel = self._text(
                attrs, "reported_channel",
                frozenset({"email", "phone", "chat", "messaging", "other"}),
            )
            add(
                5, code="ENT_EMPLOYEE_THREAT_REPORT", severity=Severity.INFO,
                title="Employee-reported suspicious communication",
                explanation=(
                    "An employee has reported a suspicious communication. Review the report "
                    "and correlate the categorical indicators with approved internal evidence."
                ),
            )
            if self._boolean(attrs, "credential_request") is True:
                add(
                    30, code="ENT_REPORTED_CREDENTIAL_REQUEST", severity=Severity.CRITICAL,
                    title="Reported request for credentials or access codes",
                    explanation="The report indicates a request for credentials or access codes; do not disclose secrets or one-time codes.",
                )
            if self._boolean(attrs, "payment_request") is True:
                add(
                    12, code="ENT_REPORTED_PAYMENT_REQUEST", severity=Severity.MEDIUM,
                    title="Reported payment request",
                    explanation="The employee report indicates a payment request that should be checked against normal procurement and approval procedures.",
                )
            if self._boolean(attrs, "urgent_payment_request") is True:
                add(
                    20, code="ENT_REPORTED_URGENT_PAYMENT", severity=Severity.HIGH,
                    title="Reported urgent payment pressure",
                    explanation="The report indicates urgency or pressure around payment; verify the request independently.",
                )
            if sender_mismatch:
                add(
                    25, code="ENT_REPORTED_SENDER_MISMATCH", severity=Severity.HIGH,
                    title="Reported sender identity mismatch",
                    explanation="The report indicates that the sender identity or domain does not match the expected party.",
                )
            if self._boolean(attrs, "reply_to_mismatch") is True:
                add(
                    20, code="ENT_REPORTED_REPLY_TO_MISMATCH", severity=Severity.HIGH,
                    title="Reported reply-to mismatch",
                    explanation="The reported reply-to identity differs from the expected sender; validate the message headers in the institution's approved environment.",
                )
            if self._boolean(attrs, "lookalike_domain") is True:
                add(
                    25, code="ENT_REPORTED_LOOKALIKE_DOMAIN", severity=Severity.HIGH,
                    title="Reported lookalike communication domain",
                    explanation="The employee report indicates a domain resembling a trusted organisation; confirm it against approved domain intelligence.",
                )
            if self._boolean(attrs, "unexpected_attachment") is True:
                add(
                    10, code="ENT_REPORTED_UNEXPECTED_ATTACHMENT", severity=Severity.MEDIUM,
                    title="Unexpected attachment reported",
                    explanation="The report indicates an unexpected attachment. Do not open or execute it outside the institution's approved security process.",
                )
            suspicious_links = self._integer(attrs, "suspicious_link_count", maximum=10000)
            if suspicious_links is not None and suspicious_links > 0:
                add(
                    10, code="ENT_REPORTED_SUSPICIOUS_LINKS", severity=Severity.MEDIUM,
                    title="Suspicious links reported",
                    explanation=f"The report records {suspicious_links} suspicious link(s); the links are not fetched or opened by this module.",
                )
            if category == "credential_harvest" and not any(f.code == "ENT_REPORTED_CREDENTIAL_REQUEST" for f in findings):
                limitations.append("The category label is user-reported context and is not independently verified.")
            if channel is None:
                limitations.append("The employee report did not include a recognised categorical reporting channel.")

        score = min(score, 100)
        if not findings:
            explanation = (
                "No configured Enterprise Shield rule was triggered by the supplied minimised "
                "attributes. This is not proof that the vendor, invoice, identity event or "
                "communication is safe."
            )
        else:
            explanation = (
                f"Enterprise Shield recorded {len(findings)} explainable finding(s) from the "
                "submitted minimised event. The priority score is for triage only and is not a "
                "probability of fraud. Human investigation is required."
            )
        explanation += " Limitations: " + " ".join(limitations)

        return DetectionResult(
            module=ModuleKey.ENTERPRISE,
            event_id=str(event.event.event_id),
            detector_version=self.detector_version,
            priority_score=score,
            severity=self._severity(score),
            findings=tuple(findings),
            explanation=explanation,
            needs_human_review=True,
        )
