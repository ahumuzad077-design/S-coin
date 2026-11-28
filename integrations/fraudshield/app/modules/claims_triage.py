from __future__ import annotations

from app.core.events import EventType, TenantBoundEvent
from app.core.tenancy import TenantContext
from app.modules.base import DetectionFinding, DetectionResult, ModuleKey, Severity


class InsuranceClaimsTriageModule:
    """Optional claims-workflow priority module; not an insurance coverage decision.

    It highlights catastrophe urgency, long-waiting claims, duplicate-reference
    indicators and incomplete evidence for a human claims handler. It never accepts,
    denies, settles or labels a claim as fraudulent.
    """

    key = ModuleKey.INSURANCE_CLAIMS
    supported_event_types = frozenset({EventType.INSURANCE_CLAIM})
    detector_version = "claims-triage-rules-0.1.0"

    def analyse(self, event: TenantBoundEvent, context: TenantContext) -> DetectionResult:
        attributes = event.event.attributes
        findings: list[DetectionFinding] = []
        score = 0

        catastrophe = attributes.get("catastrophe_flag") is True
        severity_index = attributes.get("severity_index", 0)
        days_waiting = attributes.get("days_waiting_for_review", 0)
        duplicate_refs = attributes.get("duplicate_claim_ref_count", 0)
        completeness = attributes.get("document_completeness_pct")

        if not isinstance(severity_index, int) or isinstance(severity_index, bool) or not 0 <= severity_index <= 5:
            severity_index = 0
        if not isinstance(days_waiting, int) or isinstance(days_waiting, bool) or not 0 <= days_waiting <= 3650:
            days_waiting = 0
        if not isinstance(duplicate_refs, int) or isinstance(duplicate_refs, bool) or not 0 <= duplicate_refs <= 100:
            duplicate_refs = 0
        if not isinstance(completeness, int) or isinstance(completeness, bool) or not 0 <= completeness <= 100:
            completeness = None

        if catastrophe:
            score += 25
            findings.append(DetectionFinding(
                code="CLAIM_CATASTROPHE_PRIORITY",
                severity=Severity.HIGH,
                title="Catastrophe-linked claim priority",
                explanation="The source marked this claim as catastrophe-linked; route it to the approved surge-handling workflow.",
            ))
        if severity_index > 0:
            points = severity_index * 8
            score += points
            findings.append(DetectionFinding(
                code="CLAIM_SEVERITY_INDICATOR",
                severity=Severity.MEDIUM if severity_index < 4 else Severity.HIGH,
                title="Elevated reported incident severity",
                explanation=f"The source severity index is {severity_index} of 5; verify against approved claim evidence.",
            ))
        if days_waiting >= 14:
            points = 10 if days_waiting < 30 else 20
            score += points
            findings.append(DetectionFinding(
                code="CLAIM_REVIEW_DELAY",
                severity=Severity.MEDIUM,
                title="Claim awaiting review",
                explanation=f"The claim has reportedly waited {days_waiting} days for review.",
            ))
        if duplicate_refs > 0:
            score += 25
            findings.append(DetectionFinding(
                code="CLAIM_DUPLICATE_REFERENCE",
                severity=Severity.HIGH,
                title="Potential duplicate claim reference",
                explanation=f"The source indicates {duplicate_refs} related claim reference(s); verify linkage before any decision.",
            ))
        if completeness is None:
            score += 10
            findings.append(DetectionFinding(
                code="CLAIM_EVIDENCE_COMPLETENESS_UNKNOWN",
                severity=Severity.LOW,
                title="Claim evidence completeness is unknown",
                explanation="The source did not provide a valid document-completeness value; verify required evidence before advancing the claim.",
            ))
        elif completeness < 80:
            score += 10
            findings.append(DetectionFinding(
                code="CLAIM_EVIDENCE_INCOMPLETE",
                severity=Severity.LOW,
                title="Claim evidence may be incomplete",
                explanation=f"The source reports document completeness of {completeness}%; request or verify missing evidence.",
            ))

        score = min(score, 100)
        severity = (
            Severity.CRITICAL if score >= 80 else Severity.HIGH if score >= 60
            else Severity.MEDIUM if score >= 30 else Severity.LOW
        )
        return DetectionResult(
            module=self.key,
            event_id=str(event.event.event_id),
            detector_version=self.detector_version,
            priority_score=score,
            severity=severity,
            findings=tuple(findings),
            explanation=(
                "Claims workflow priority indicators only. This assessment does not "
                "determine coverage, settlement, liability or fraud; a qualified claims "
                "handler must review the underlying evidence."
            ),
            needs_human_review=True,
        )
