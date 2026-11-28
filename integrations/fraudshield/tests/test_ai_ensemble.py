import asyncio
from datetime import datetime, timezone
from uuid import uuid4

import pytest
from pydantic import ValidationError

from app.core.events import EventInput, EventType, bind_event_to_tenant
from app.core.tenancy import Role, TenantContext, TenantContextError
from app.models.ensemble import (
    ContextDocument,
    EnsembleInput,
    EnsemblePolicy,
    EnsembleRiskEngine,
    ModelFamily,
    ModelSignal,
)
from app.models.evaluation import binary_classification_metrics, latency_percentiles
from app.modules.base import ModuleKey
from app.modules.claims_triage import InsuranceClaimsTriageModule


def make_context(tenant_id="tenant-one"):
    return TenantContext(
        tenant_id=tenant_id,
        actor_id="analyst-1",
        roles=frozenset({Role.ANALYST}),
        auth_method="unit-test",
    )


def make_bound_event(event_type=EventType.BANKING_TRANSACTION, context=None, attributes=None):
    context = context or make_context()
    event = EventInput(
        event_id=uuid4(),
        event_type=event_type,
        occurred_at=datetime(2026, 10, 30, 9, 0, tzinfo=timezone.utc),
        source="synthetic-test",
        subject_ref="opaque-subject-123",
        attributes=attributes or {"amount_minor": 250000, "velocity": 4},
    )
    return bind_event_to_tenant(event, context=context)


class FakeStructuredModel:
    def __init__(self, model_id, family, score, confidence=0.9, delay=0):
        self.model_id = model_id
        self.model_version = "test-1"
        self.family = family
        self.score = score
        self.confidence = confidence
        self.delay = delay
        self.received_features = None

    async def predict(self, features):
        if self.delay:
            await asyncio.sleep(self.delay)
        assert "amount_minor" in features
        self.received_features = dict(features)
        return ModelSignal(
            priority_score=self.score,
            confidence_index=self.confidence,
            rationale_codes=("SYNTHETIC_TEST_SIGNAL",),
        )


class FakeEncoder:
    model_id = "encoder-context"
    model_version = "encoder-test-1"
    family = ModelFamily.ENCODER_LLM

    async def predict_context(self, document):
        assert document.redaction_reviewed is True
        assert "fictional" in document.content.lower()
        return ModelSignal(
            priority_score=51,
            confidence_index=0.9,
            rationale_codes=("CONTEXTUAL_LANGUAGE_SIGNAL",),
        )


def two_structured_models(score_a=48, score_b=52, delay_b=0):
    return [
        FakeStructuredModel("logreg-test", ModelFamily.LOGISTIC_REGRESSION, score_a),
        FakeStructuredModel("forest-test", ModelFamily.RANDOM_FOREST, score_b, delay=delay_b),
    ]


def test_ensemble_combines_structured_models_and_encoder_context():
    context = make_context()
    event = make_bound_event(context=context)
    document = ContextDocument(
        source_type="transaction_memo",
        content="Fictional payment note for synthetic review.",
        redaction_reviewed=True,
    )
    engine = EnsembleRiskEngine(two_structured_models(), FakeEncoder())
    result = asyncio.run(engine.analyse(
        EnsembleInput(event=event, context_document=document), context=context
    ))
    assert result.status == "scored"
    assert len(result.contributions) == 3
    assert 45 <= result.priority_score <= 55
    assert result.requires_human_review is False
    assert result.score_semantics.startswith("Operational priority score")


def test_structured_models_receive_only_event_type_allowlisted_features():
    context = make_context()
    event = make_bound_event(
        context=context,
        attributes={
            "amount_minor": 250000,
            "velocity": 4,
            "customer_address": "Fictional private address",
            "internal_free_text": "Do not pass this unapproved field to a model.",
        },
    )
    models = two_structured_models()
    engine = EnsembleRiskEngine(models)
    asyncio.run(engine.analyse(EnsembleInput(event=event), context=context))
    assert "amount_minor" in models[0].received_features
    assert "velocity" in models[0].received_features
    assert "customer_address" not in models[0].received_features
    assert "internal_free_text" not in models[0].received_features


def test_model_disagreement_escalates_to_human_review():
    context = make_context()
    event = make_bound_event(context=context)
    engine = EnsembleRiskEngine(two_structured_models(10, 90))
    result = asyncio.run(engine.analyse(EnsembleInput(event=event), context=context))
    assert result.requires_human_review is True
    assert "model_disagreement" in result.escalation_reasons


def test_single_structured_model_is_not_sufficient_for_ensemble():
    context = make_context()
    event = make_bound_event(context=context)
    engine = EnsembleRiskEngine([
        FakeStructuredModel("logreg-only", ModelFamily.LOGISTIC_REGRESSION, 45)
    ])
    result = asyncio.run(engine.analyse(EnsembleInput(event=event), context=context))
    assert result.requires_human_review is True
    assert "insufficient_structured_model_votes" in result.escalation_reasons


def test_model_timeout_is_recorded_and_escalated():
    context = make_context()
    event = make_bound_event(context=context)
    models = two_structured_models(delay_b=0.05)
    engine = EnsembleRiskEngine(
        models,
        policy=EnsemblePolicy(model_timeout_ms=5, latency_budget_ms=100),
    )
    result = asyncio.run(engine.analyse(EnsembleInput(event=event), context=context))
    assert result.requires_human_review is True
    assert any(failure.failure_code == "timeout" for failure in result.failures)
    assert "one_or_more_models_failed" in result.escalation_reasons


def test_cross_tenant_event_is_rejected_before_model_calls():
    owner = make_context("tenant-owner")
    attacker = make_context("tenant-other")
    event = make_bound_event(context=owner)
    engine = EnsembleRiskEngine(two_structured_models())
    with pytest.raises(TenantContextError):
        asyncio.run(engine.analyse(EnsembleInput(event=event), context=attacker))


def test_context_document_requires_redaction_review_and_is_bounded():
    with pytest.raises(ValidationError):
        ContextDocument(
            source_type="case_note",
            content="Unreviewed content",
            redaction_reviewed=False,
        )
    with pytest.raises(ValidationError):
        ContextDocument(
            source_type="case_note",
            content="x" * 4001,
            redaction_reviewed=True,
        )


def test_binary_classification_metrics_include_false_positive_and_false_negative_rates():
    result = binary_classification_metrics(
        actual=[1, 1, 0, 0, 1, 0],
        predicted=[1, 0, 1, 0, 1, 0],
    )
    assert result.true_positive == 2
    assert result.true_negative == 2
    assert result.false_positive == 1
    assert result.false_negative == 1
    assert result.precision == pytest.approx(2 / 3)
    assert result.recall == pytest.approx(2 / 3)
    assert result.false_positive_rate == pytest.approx(1 / 3)
    assert result.false_negative_rate == pytest.approx(1 / 3)


def test_binary_metrics_reject_empty_mismatched_and_invalid_labels():
    with pytest.raises(ValueError):
        binary_classification_metrics([], [])
    with pytest.raises(ValueError):
        binary_classification_metrics([True], [True, False])
    with pytest.raises(ValueError):
        binary_classification_metrics([2], [1])


def test_latency_percentiles_are_reproducible():
    result = latency_percentiles([12.0, 4.0, 20.0, 8.0, 16.0])
    assert result["p50_ms"] == 12.0
    assert result["p95_ms"] == 20.0
    assert result["p99_ms"] == 20.0
    assert result["max_ms"] == 20.0


def test_latency_percentiles_reject_invalid_samples():
    with pytest.raises(ValueError):
        latency_percentiles([])
    with pytest.raises(ValueError):
        latency_percentiles([1.0, -1.0])


def test_insurance_claims_module_only_accepts_claim_event_and_prioritises_human_review():
    context = make_context()
    event = make_bound_event(
        event_type=EventType.INSURANCE_CLAIM,
        context=context,
        attributes={
            "catastrophe_flag": True,
            "severity_index": 4,
            "days_waiting_for_review": 35,
            "duplicate_claim_ref_count": 1,
            "document_completeness_pct": 55,
        },
    )
    module = InsuranceClaimsTriageModule()
    result = module.analyse(event, context)
    assert result.module == ModuleKey.INSURANCE_CLAIMS
    assert result.priority_score == 100
    assert result.needs_human_review is True
    assert any(f.code == "CLAIM_DUPLICATE_REFERENCE" for f in result.findings)
    assert "does not determine coverage" in result.explanation


def test_claims_module_treats_missing_document_completeness_as_unknown():
    context = make_context()
    event = make_bound_event(
        event_type=EventType.INSURANCE_CLAIM,
        context=context,
        attributes={
            "catastrophe_flag": False,
            "severity_index": 0,
            "days_waiting_for_review": 2,
            "duplicate_claim_ref_count": 0,
        },
    )
    result = InsuranceClaimsTriageModule().analyse(event, context)
    assert result.priority_score == 10
    assert any(f.code == "CLAIM_EVIDENCE_COMPLETENESS_UNKNOWN" for f in result.findings)
    assert result.needs_human_review is True


def test_claims_module_does_not_mark_a_normal_claim_as_fraud():
    context = make_context()
    event = make_bound_event(
        event_type=EventType.INSURANCE_CLAIM,
        context=context,
        attributes={
            "catastrophe_flag": False,
            "severity_index": 0,
            "days_waiting_for_review": 2,
            "duplicate_claim_ref_count": 0,
            "document_completeness_pct": 100,
        },
    )
    result = InsuranceClaimsTriageModule().analyse(event, context)
    assert result.priority_score == 0
    assert result.findings == ()
    assert result.needs_human_review is True
