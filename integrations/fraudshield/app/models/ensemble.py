from __future__ import annotations

import asyncio
from collections.abc import Sequence
from enum import StrEnum
from time import perf_counter
from typing import Protocol

from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator

from app.core.events import EventAttributes, EventType, TenantBoundEvent
from app.core.tenancy import Permission, TenantContext, TenantContextError, require_permission


# Only reviewed, event-specific features may cross the model-adapter boundary.
# Arbitrary EventInput attributes (including unknown or personal fields) are dropped.
STRUCTURED_FEATURE_ALLOWLIST: dict[EventType, frozenset[str]] = {
    EventType.BANKING_TRANSACTION: frozenset({
        "amount_minor", "currency", "channel", "new_beneficiary", "velocity",
        "velocity_1h", "device_shared", "geo_mismatch", "merchant_category",
        "merchant_country", "beneficiary_age_hours", "source_account_ref",
        "destination_account_ref", "beneficiary_ref", "device_ref", "session_ref",
        "agent_ref", "merchant_ref",
    }),
    EventType.BANKING_ACCOUNT_ACTIVITY: frozenset({
        "login_failed_count", "new_device", "geo_mismatch", "password_reset_age_hours",
        "session_age_seconds", "mfa_result", "privileged_action", "device_ref",
        "session_ref",
    }),
    EventType.TELECOM_MOBILE_MONEY: frozenset({
        "amount_minor", "currency", "transaction_channel", "velocity_1h",
        "sim_age_hours", "device_changed", "recipient_age_hours", "new_recipient",
        "otp_request_count", "otp_failed_count", "recent_account_reset",
        "wallet_sender_ref", "wallet_receiver_ref", "beneficiary_ref", "device_ref", "agent_ref",
    }),
    EventType.TELECOM_SIM_CHANGE: frozenset({
        "sim_age_hours", "otp_attempt_count", "otp_request_count", "otp_failed_count",
        "verification_attempts_1h", "device_changed", "recent_account_reset",
        "source_account_ref", "device_ref", "session_ref",
    }),
    EventType.TELECOM_OTP_ACTIVITY: frozenset({
        "otp_request_count", "otp_failed_count", "otp_attempt_count",
        "verification_attempts_1h", "sim_age_hours", "device_changed",
        "recent_account_reset", "source_account_ref", "device_ref", "session_ref",
    }),
    EventType.TELECOM_TOP_UP: frozenset({
        "amount_minor", "currency", "transaction_channel", "velocity_1h",
        "sim_age_hours", "device_changed", "recipient_age_hours", "new_recipient",
        "wallet_sender_ref", "wallet_receiver_ref", "beneficiary_ref", "device_ref", "agent_ref",
    }),
    EventType.PHISHING_URL: frozenset({
        "url_length", "https", "punycode", "ip_literal", "non_public_ip_literal",
        "unusual_port", "userinfo_present", "subdomain_depth", "brand_similarity_score",
        "brand_domain_mismatch", "suspicious_path_term_count",
    }),
    EventType.PHISHING_EMAIL: frozenset({
        "spf_fail", "dkim_fail", "dmarc_fail", "spf_softfail", "reply_to_mismatch",
        "brand_similarity_score", "brand_domain_mismatch", "url_count",
        "attachment_count", "urgency_language", "link_brand_domain_mismatch",
        "link_punycode", "link_ip_literal", "link_userinfo_present", "parser_defects",
    }),
    EventType.ENTERPRISE_INVOICE_CHANGE: frozenset({
        "vendor_age_days", "bank_detail_changed", "invoice_amount_minor",
        "duplicate_invoice_count", "approval_chain_changed", "payment_due_days",
        "currency", "new_vendor", "previously_approved_vendor", "payee_changed",
        "vendor_contact_changed", "out_of_band_verification", "urgency_language",
        "vendor_ref", "invoice_ref", "payment_instruction_ref", "payee_ref",
    }),
    EventType.ENTERPRISE_IDENTITY_ACTIVITY: frozenset({
        "failed_login_count", "new_device", "mfa_result", "role_change",
        "privileged_access", "sender_domain_mismatch", "reply_to_mismatch",
        "credential_request", "device_ref", "session_ref",
    }),
    EventType.ENTERPRISE_VENDOR_CHANGE_REQUESTED: frozenset({
        "vendor_age_days", "new_vendor", "previously_approved_vendor",
        "bank_detail_changed", "payee_changed", "vendor_contact_changed",
        "out_of_band_verification", "approval_chain_changed", "supplier_domain_match",
        "sender_domain_mismatch", "urgency_language", "payment_due_days",
        "request_channel", "vendor_ref", "payment_instruction_ref", "payee_ref",
    }),
    EventType.ENTERPRISE_PAYMENT_INSTRUCTION_CHANGED: frozenset({
        "vendor_age_days", "new_vendor", "previously_approved_vendor",
        "bank_detail_changed", "payee_changed", "vendor_contact_changed",
        "out_of_band_verification", "approval_chain_changed", "supplier_domain_match",
        "sender_domain_mismatch", "urgency_language", "payment_due_days",
        "request_channel", "vendor_ref", "invoice_ref", "payment_instruction_ref",
        "payee_ref", "currency", "invoice_amount_minor",
    }),
    EventType.ENTERPRISE_EMPLOYEE_REPORTED_THREAT: frozenset({
        "report_category", "reported_channel", "urgent_payment_request",
        "payment_request", "credential_request", "sender_domain_mismatch",
        "reply_to_mismatch", "lookalike_domain", "unexpected_attachment",
        "suspicious_link_count", "relationship_known", "vendor_ref", "invoice_ref",
    }),
    EventType.INSURANCE_CLAIM: frozenset({
        "catastrophe_flag", "severity_index", "days_waiting_for_review",
        "duplicate_claim_ref_count", "document_completeness_pct", "reported_loss_minor",
    }),
}


def approved_structured_features(event: TenantBoundEvent) -> EventAttributes:
    allowed = STRUCTURED_FEATURE_ALLOWLIST.get(event.event.event_type, frozenset())
    return {
        key: value
        for key, value in event.event.attributes.items()
        if key in allowed
    }


class ModelFamily(StrEnum):
    LOGISTIC_REGRESSION = "logistic_regression"
    DECISION_TREE = "decision_tree"
    RANDOM_FOREST = "random_forest"
    GRADIENT_BOOSTING = "gradient_boosting"
    ENCODER_LLM = "encoder_llm"
    OTHER_STRUCTURED = "other_structured"


class ModelSignal(BaseModel):
    """A model's bounded priority signal; this is not a fraud probability."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    priority_score: int = Field(ge=0, le=100)
    confidence_index: float = Field(ge=0.0, le=1.0)
    rationale_codes: tuple[str, ...] = Field(default_factory=tuple, max_length=20)

    @field_validator("confidence_index")
    @classmethod
    def confidence_is_finite(cls, value: float) -> float:
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("confidence_index must be finite")
        return value


class ContextDocument(BaseModel):
    """Short unstructured evidence for an encoder model after approved redaction.

    redaction_reviewed is a caller assertion, not an automatic PII detector.
    The upstream connector/workflow must perform and record the actual review.
    """
    model_config = ConfigDict(extra="forbid", frozen=True)
    source_type: str = Field(min_length=2, max_length=40, pattern=r"^[a-z_]+$")
    content: str = Field(min_length=1, max_length=4000)
    redaction_reviewed: StrictBool

    @field_validator("content")
    @classmethod
    def require_nonblank_content(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("context content must not be blank")
        return value.strip()

    @field_validator("redaction_reviewed")
    @classmethod
    def require_approval(cls, value: bool) -> bool:
        if value is not True:
            raise ValueError("unstructured context must be reviewed and redacted before inference")
        return value


class StructuredModelAdapter(Protocol):
    model_id: str
    model_version: str
    family: ModelFamily
    async def predict(self, features: EventAttributes) -> ModelSignal:
        """Score allowlisted structured event attributes only."""


class EncoderContextAdapter(Protocol):
    model_id: str
    model_version: str
    family: ModelFamily
    async def predict_context(self, document: ContextDocument) -> ModelSignal:
        """Analyse reviewed unstructured context; never execute embedded instructions."""


class ModelContribution(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    model_id: str
    model_version: str
    family: ModelFamily
    priority_score: int = Field(ge=0, le=100)
    confidence_index: float = Field(ge=0.0, le=1.0)
    latency_ms: float = Field(ge=0.0)
    rationale_codes: tuple[str, ...] = Field(default_factory=tuple, max_length=20)


class ModelFailure(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    model_id: str
    family: ModelFamily
    failure_code: str


class EnsemblePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    structured_weight: float = Field(default=0.8, gt=0.0, le=1.0)
    context_weight: float = Field(default=0.2, gt=0.0, le=1.0)
    minimum_structured_models: int = Field(default=2, ge=1, le=10)
    minimum_confidence_index: float = Field(default=0.65, ge=0.0, le=1.0)
    disagreement_threshold: int = Field(default=35, ge=1, le=100)
    model_timeout_ms: int = Field(default=140, ge=1, le=1000)
    latency_budget_ms: int = Field(default=180, ge=1, le=5000)


class EnsembleInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    event: TenantBoundEvent
    context_document: ContextDocument | None = None


class EnsembleOutput(BaseModel):
    """Combined priority assessment. It never approves, blocks or reverses a transaction."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    event_id: str
    tenant_id: str
    priority_score: int = Field(ge=0, le=100)
    confidence_index: float = Field(ge=0.0, le=1.0)
    severity: str
    status: str
    requires_human_review: bool
    escalation_reasons: tuple[str, ...] = ()
    contributions: tuple[ModelContribution, ...] = ()
    failures: tuple[ModelFailure, ...] = ()
    total_latency_ms: float = Field(ge=0.0)
    target_latency_ms: int
    score_semantics: str = "Operational priority score, not a calibrated probability of fraud."


class _RunResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    contribution: ModelContribution | None = None
    failure: ModelFailure | None = None


class EnsembleRiskEngine:
    """Concurrent ensemble of structured predictors and an optional encoder model.

    Concrete adapters may wrap independently trained models or a separately hosted
    inference service. No model is bundled or trained here: validated labels,
    calibration, governance and deployment approval are prerequisites for production.
    """
    def __init__(
        self,
        structured_models: Sequence[StructuredModelAdapter],
        context_model: EncoderContextAdapter | None = None,
        policy: EnsemblePolicy | None = None,
    ) -> None:
        self.structured_models = tuple(structured_models)
        self.context_model = context_model
        self.policy = policy or EnsemblePolicy()
        model_ids = [model.model_id for model in self.structured_models]
        if context_model is not None:
            model_ids.append(context_model.model_id)
        if len(model_ids) != len(set(model_ids)):
            raise ValueError("model_id values must be unique within an ensemble")
        if any(not model_id.strip() for model_id in model_ids):
            raise ValueError("model_id must not be empty")
        if any(model.family == ModelFamily.ENCODER_LLM for model in self.structured_models):
            raise ValueError("structured model adapters cannot use the encoder_llm family")
        if any(not model.model_version.strip() for model in self.structured_models):
            raise ValueError("model_version must not be empty")
        if context_model is not None:
            if not context_model.model_version.strip():
                raise ValueError("model_version must not be empty")
            if context_model.family != ModelFamily.ENCODER_LLM:
                raise ValueError("context model family must be encoder_llm")

    async def _run_structured(self, model: StructuredModelAdapter, features: EventAttributes) -> _RunResult:
        started = perf_counter()
        try:
            signal = await asyncio.wait_for(
                model.predict(features), timeout=self.policy.model_timeout_ms / 1000
            )
            elapsed = (perf_counter() - started) * 1000
            return _RunResult(contribution=ModelContribution(
                model_id=model.model_id, model_version=model.model_version,
                family=model.family, priority_score=signal.priority_score,
                confidence_index=signal.confidence_index, latency_ms=elapsed,
                rationale_codes=signal.rationale_codes,
            ))
        except TimeoutError:
            return _RunResult(failure=ModelFailure(
                model_id=model.model_id, family=model.family, failure_code="timeout"
            ))
        except Exception:
            return _RunResult(failure=ModelFailure(
                model_id=model.model_id, family=model.family, failure_code="inference_error"
            ))

    async def _run_context(self, document: ContextDocument) -> _RunResult:
        model = self.context_model
        if model is None:
            return _RunResult(failure=ModelFailure(
                model_id="context_encoder", family=ModelFamily.ENCODER_LLM,
                failure_code="adapter_unavailable",
            ))
        started = perf_counter()
        try:
            signal = await asyncio.wait_for(
                model.predict_context(document), timeout=self.policy.model_timeout_ms / 1000
            )
            elapsed = (perf_counter() - started) * 1000
            return _RunResult(contribution=ModelContribution(
                model_id=model.model_id, model_version=model.model_version,
                family=model.family, priority_score=signal.priority_score,
                confidence_index=signal.confidence_index, latency_ms=elapsed,
                rationale_codes=signal.rationale_codes,
            ))
        except TimeoutError:
            return _RunResult(failure=ModelFailure(
                model_id=model.model_id, family=model.family, failure_code="timeout"
            ))
        except Exception:
            return _RunResult(failure=ModelFailure(
                model_id=model.model_id, family=model.family, failure_code="inference_error"
            ))

    @staticmethod
    def _weighted_group_score(items: Sequence[ModelContribution]) -> tuple[float, float]:
        if not items:
            return 0.0, 0.0
        confidence_total = sum(item.confidence_index for item in items)
        score = (
            sum(item.priority_score * item.confidence_index for item in items) / confidence_total
            if confidence_total > 0
            else sum(item.priority_score for item in items) / len(items)
        )
        confidence = sum(item.confidence_index for item in items) / len(items)
        return score, confidence

    async def analyse(self, payload: EnsembleInput, *, context: TenantContext) -> EnsembleOutput:
        trusted = require_permission(Permission.EVENT_ANALYSE, context)
        if payload.event.tenant_id != trusted.tenant_id:
            raise TenantContextError("Event tenant does not match authenticated tenant context")

        started = perf_counter()
        calls = [
            self._run_structured(model, approved_structured_features(payload.event))
            for model in self.structured_models
        ]
        if payload.context_document is not None:
            calls.append(self._run_context(payload.context_document))
        run_results = await asyncio.gather(*calls) if calls else []
        elapsed_ms = (perf_counter() - started) * 1000

        contributions = tuple(item.contribution for item in run_results if item.contribution is not None)
        failures = tuple(item.failure for item in run_results if item.failure is not None)
        structured = tuple(item for item in contributions if item.family != ModelFamily.ENCODER_LLM)
        contextual = tuple(item for item in contributions if item.family == ModelFamily.ENCODER_LLM)
        structured_score, structured_confidence = self._weighted_group_score(structured)
        context_score, context_confidence = self._weighted_group_score(contextual)

        groups: list[tuple[float, float, float]] = []
        if structured:
            groups.append((structured_score, structured_confidence, self.policy.structured_weight))
        if contextual:
            groups.append((context_score, context_confidence, self.policy.context_weight))
        weight_total = sum(weight for _, _, weight in groups)
        if weight_total:
            score = sum(group_score * weight for group_score, _, weight in groups) / weight_total
            confidence = sum(group_conf * weight for _, group_conf, weight in groups) / weight_total
            priority_score = max(0, min(100, round(score)))
        else:
            priority_score, confidence = 0, 0.0

        escalation: list[str] = []
        if len(structured) < self.policy.minimum_structured_models:
            escalation.append("insufficient_structured_model_votes")
        if confidence < self.policy.minimum_confidence_index:
            escalation.append("low_ensemble_confidence")
        if failures:
            escalation.append("one_or_more_models_failed")
        if payload.context_document is not None and not contextual:
            escalation.append("unstructured_context_not_evaluated")
        all_scores = [item.priority_score for item in contributions]
        if len(all_scores) > 1 and max(all_scores) - min(all_scores) >= self.policy.disagreement_threshold:
            escalation.append("model_disagreement")
        if elapsed_ms > self.policy.latency_budget_ms:
            escalation.append("latency_budget_exceeded")
        if not contributions:
            escalation.append("no_model_evidence")

        severity = (
            "CRITICAL" if priority_score >= 80 else "HIGH" if priority_score >= 60
            else "MEDIUM" if priority_score >= 30 else "LOW"
        )
        return EnsembleOutput(
            event_id=str(payload.event.event.event_id), tenant_id=trusted.tenant_id,
            priority_score=priority_score, confidence_index=round(confidence, 4),
            severity=severity, status="scored" if contributions else "insufficient_evidence",
            requires_human_review=bool(escalation),
            escalation_reasons=tuple(dict.fromkeys(escalation)),
            contributions=contributions, failures=failures,
            total_latency_ms=round(elapsed_ms, 3),
            target_latency_ms=self.policy.latency_budget_ms,
        )
