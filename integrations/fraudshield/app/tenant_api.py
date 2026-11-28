from __future__ import annotations

import re
import time
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.core.events import EventInput, EventType, bind_event_to_tenant
from app.core.tenant_store import (
    IdempotencyConflict,
    InvalidAlertTransition,
    TenantDataStore,
    tenant_store,
)
from app.core.tenancy import (
    Permission,
    TenantContext,
    TenantContextError,
    require_permission,
)
from app.models.ensemble import STRUCTURED_FEATURE_ALLOWLIST
from app.modules.banking import BankingDetectionModule
from app.modules.telecom import TelecomDetectionModule
from app.modules.phishing import PhishingDetectionModule
from app.modules.enterprise import EnterpriseDetectionModule
from app.modules.base import ModuleKey
from app.modules.registry import ModuleNotEnabledError, ModuleRegistry
from app.core.network_worker import is_onboarded_bank
from app.modules.intelligence_sharing import (
    IntelligenceConfigurationError,
    IntelligenceEntityType,
    IntelligencePurpose,
)


router = APIRouter(prefix="/api/v1", tags=["tenant event ingestion"])

banking_module = BankingDetectionModule()
telecom_module = TelecomDetectionModule()
phishing_module = PhishingDetectionModule()
enterprise_module = EnterpriseDetectionModule()
module_registry = ModuleRegistry()
module_registry.register(banking_module)
module_registry.register(telecom_module)
module_registry.register(phishing_module)
module_registry.register(enterprise_module)


class CaseNoteInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note_text: str = Field(min_length=1, max_length=2000)

    @field_validator("note_text")
    @classmethod
    def note_must_not_be_blank(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("note_text must not be blank")
        return clean


class AlertStatusInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str = Field(pattern="^(triaged|investigating|resolved)$")
    reason: str = Field(default="", max_length=500)


class CreateConsortiumInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    display_name: str = Field(min_length=3, max_length=120)
    policy_version: str = Field(min_length=2, max_length=40, pattern="^[A-Za-z0-9][A-Za-z0-9._:-]+$")
    minimum_independent_sources: int = Field(default=2, ge=2, le=5)


class MembershipRequestInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agreement_version: str = Field(min_length=2, max_length=40)


class MembershipAdminInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: str = Field(min_length=1, max_length=128)
    reason_code: str = Field(default="governance_request", pattern="^(agreement_withdrawn|membership_review|governance_request)$")


class SharedIndicatorProposalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    consortium_id: UUID
    entity_type: IntelligenceEntityType
    opaque_reference: str = Field(min_length=16, max_length=128, pattern="^[A-Za-z][A-Za-z0-9._:-]{15,127}$")
    pattern_code: str = Field(min_length=1, max_length=80)
    source_alert_id: UUID
    expires_in_days: int = Field(default=30, ge=1, le=90)


class SharedIndicatorRevocationInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason_code: str = Field(pattern="^(consent_withdrawn|incorrect_indicator|stale_indicator|governance_request)$")


class SharedIntelligenceQueryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    consortium_id: UUID
    entity_type: IntelligenceEntityType
    opaque_reference: str = Field(min_length=16, max_length=128, pattern="^[A-Za-z][A-Za-z0-9._:-]{15,127}$")
    case_alert_id: UUID
    purpose: IntelligencePurpose


class AlertFeedback(BaseModel):
    model_config = ConfigDict(extra="forbid")
    label: str = Field(
        pattern="^(true_positive|false_positive|inconclusive|needs_more_information)$"
    )
    note: str = Field(default="", max_length=1000)


def get_store() -> TenantDataStore:
    return tenant_store


def get_authenticated_tenant(
    authorization: str | None = Header(default=None, alias="Authorization"),
    store: TenantDataStore = Depends(get_store),
) -> TenantContext:
    """Resolve tenant identity only from a hashed, server-stored API credential."""
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Valid bearer credential required")
    api_key = authorization[7:].strip()
    if not api_key:
        raise HTTPException(status_code=401, detail="Valid bearer credential required")
    context = store.authenticate(api_key)
    if context is None:
        raise HTTPException(status_code=401, detail="Invalid or inactive credential")
    return context


def _require(context: TenantContext, permission: Permission) -> None:
    try:
        require_permission(permission, context)
    except TenantContextError:
        raise HTTPException(status_code=403, detail="Insufficient permission") from None


def _validate_ingestion_attributes(event: EventInput) -> None:
    if event.event_type in {EventType.PHISHING_URL, EventType.PHISHING_EMAIL}:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "USE_PHISHING_ANALYSIS_ENDPOINT",
                "message": "Submit raw URL or email content only to the dedicated phishing analysis endpoints; raw content is not stored.",
            },
        )
    if event.subject_ref and not re.fullmatch(r"[A-Za-z][A-Za-z0-9._:-]{7,127}", event.subject_ref):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "OPAQUE_SUBJECT_REFERENCE_REQUIRED",
                "message": "subject_ref must be an opaque token-style reference, not a direct identifier.",
            },
        )
    allowed = STRUCTURED_FEATURE_ALLOWLIST.get(event.event_type, frozenset())
    unexpected = sorted(set(event.attributes) - allowed)
    if unexpected:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "UNAPPROVED_EVENT_ATTRIBUTES",
                "message": "Event contains attributes not approved for this event type.",
                "attributes": unexpected,
            },
        )


@router.post("/events")
def ingest_event(
    event: EventInput,
    response: Response,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    started_at = time.perf_counter()
    _require(context, Permission.EVENT_INGEST)
    # Service credentials are bound to one bank adapter source. Never trust a
    # client-supplied source label when an adapter key has a server-side binding.
    if context.source_system:
        event = event.model_copy(update={"source": context.source_system})
    if (
        context.allowed_event_types is not None
        and event.event_type.value not in context.allowed_event_types
    ):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "EVENT_TYPE_NOT_ENABLED",
                "message": "This adapter key is not enabled for the submitted banking event type.",
            },
        )
    _validate_ingestion_attributes(event)
    bank_tenant = is_onboarded_bank(store, context.tenant_id)
    detection = None
    additional_detections = ()
    if event.event_type in banking_module.supported_event_types:
        enabled = {
            ModuleKey(key)
            for key in store.enabled_modules(context.tenant_id)
            if key in {module.value for module in ModuleKey}
        }
        try:
            bound_event = bind_event_to_tenant(event, context=context)
            detection = module_registry.analyse(
                ModuleKey.BANKING,
                bound_event,
                context=context,
                enabled_modules=enabled,
            )
        except ModuleNotEnabledError:
            detection = None
    elif event.event_type in telecom_module.supported_event_types:
        enabled = {
            ModuleKey(key)
            for key in store.enabled_modules(context.tenant_id)
            if key in {module.value for module in ModuleKey}
        }
        try:
            bound_event = bind_event_to_tenant(event, context=context)
            telecom_detection = module_registry.analyse(
                ModuleKey.TELECOM,
                bound_event,
                context=context,
                enabled_modules=enabled,
            )
            additional_detections = (telecom_detection,)
        except ModuleNotEnabledError:
            additional_detections = ()
    elif event.event_type in enterprise_module.supported_event_types:
        enabled = {
            ModuleKey(key)
            for key in store.enabled_modules(context.tenant_id)
            if key in {module.value for module in ModuleKey}
        }
        try:
            bound_event = bind_event_to_tenant(event, context=context)
            enterprise_detection = module_registry.analyse(
                ModuleKey.ENTERPRISE,
                bound_event,
                context=context,
                enabled_modules=enabled,
            )
            additional_detections = (enterprise_detection,)
        except ModuleNotEnabledError:
            additional_detections = ()

    try:
        defer_network = bank_tenant and event.event_type in {
            EventType.BANKING_TRANSACTION,
            EventType.BANKING_ACCOUNT_ACTIVITY,
        }
        duplicate, event_id = store.ingest_event(
            context,
            event,
            detection=detection,
            additional_detections=additional_detections,
            defer_network_analysis=defer_network,
        )
    except IdempotencyConflict:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "EVENT_ID_CONFLICT",
                "message": "event_id has already been used for a different payload in this tenant.",
            },
        ) from None
    except PermissionError:
        raise HTTPException(status_code=403, detail="Tenant is not active") from None

    response.status_code = 200 if duplicate else 202
    processing_ms = round((time.perf_counter() - started_at) * 1000, 3)
    response.headers["X-FraudShield-Processing-Ms"] = f"{processing_ms:.3f}"
    response.headers["X-FraudShield-Latency-Budget"] = "met" if processing_ms <= 200 else "exceeded"
    return {
        "status": "duplicate" if duplicate else "accepted",
        "event_id": event_id,
        "tenant_id": context.tenant_id,
        "message": (
            "The identical event was already accepted."
            if duplicate
            else "Event accepted into the tenant-scoped evaluation store."
        ),
        "assessment": store.get_assessment(context.tenant_id, event_id, module_key="banking"),
        "telecom_assessment": store.get_assessment(context.tenant_id, event_id, module_key="telecom"),
        "enterprise_assessment": store.get_assessment(context.tenant_id, event_id, module_key="enterprise"),
        "network_assessment": (
            None if bank_tenant
            else store.get_assessment(context.tenant_id, event_id, module_key="network")
        ),
        "network_analysis_status": "queued" if bank_tenant and event.event_type in {
            EventType.BANKING_TRANSACTION, EventType.BANKING_ACCOUNT_ACTIVITY
        } else "synchronous",
        "network_relationships_recorded": (
            None if bank_tenant
            else store.network_overview(context.tenant_id)["relationship_count"]
        ),
        "processing_ms": processing_ms,
        "latency_target_ms": 200,
        "latency_budget_status": "met" if processing_ms <= 200 else "exceeded",
        "decision_boundary": (
            "The synchronous Banking Shield assessment is a deterministic operational priority "
            "signal requiring human review. Network pattern analysis is deferred for onboarded "
            "bank tenants. no payment, SIM or account action was performed, and no invoice, "
            "vendor or payment instruction was changed."
        ),
    }


@router.post("/intelligence/consortia")
def create_intelligence_consortium(
    payload: CreateConsortiumInput,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.INTELLIGENCE_ADMIN)
    try:
        return store.create_intelligence_consortium(
            display_name=payload.display_name,
            policy_version=payload.policy_version,
            minimum_independent_sources=payload.minimum_independent_sources,
            actor_id=context.actor_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.post("/intelligence/consortia/{consortium_id}/membership")
def request_intelligence_membership(
    consortium_id: UUID,
    payload: MembershipRequestInput,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.INTELLIGENCE_MEMBERSHIP_REQUEST)
    try:
        return store.request_intelligence_membership(
            consortium_id=str(consortium_id),
            tenant_id=context.tenant_id,
            actor_id=context.actor_id,
            agreement_version=payload.agreement_version,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.post("/intelligence/consortia/{consortium_id}/membership/approve")
def approve_intelligence_membership(
    consortium_id: UUID,
    payload: MembershipAdminInput,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.INTELLIGENCE_ADMIN)
    try:
        result = store.approve_intelligence_membership(
            consortium_id=str(consortium_id),
            tenant_id=payload.tenant_id,
            actor_id=context.actor_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    if result is None:
        raise HTTPException(status_code=404, detail="Membership request not found")
    return result


@router.post("/intelligence/consortia/{consortium_id}/membership/revoke")
def revoke_intelligence_membership(
    consortium_id: UUID,
    payload: MembershipAdminInput,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.INTELLIGENCE_ADMIN)
    try:
        result = store.revoke_intelligence_membership(
            consortium_id=str(consortium_id),
            tenant_id=payload.tenant_id,
            actor_id=context.actor_id,
            reason_code=payload.reason_code,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if result is None:
        raise HTTPException(status_code=404, detail="Membership not found")
    return result


@router.post("/intelligence/consortia/{consortium_id}/membership/withdraw")
def withdraw_intelligence_membership(
    consortium_id: UUID,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.INTELLIGENCE_MEMBERSHIP_REQUEST)
    result = store.withdraw_intelligence_membership(
        consortium_id=str(consortium_id),
        tenant_id=context.tenant_id,
        actor_id=context.actor_id,
    )
    if result is None:
        raise HTTPException(status_code=404, detail="Membership not found")
    return result


@router.get("/intelligence/memberships")
def list_intelligence_memberships(
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.TENANT_READ)
    return {"items": store.list_intelligence_memberships(context.tenant_id)}


@router.post("/intelligence/indicators")
def propose_shared_intelligence(
    payload: SharedIndicatorProposalInput,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.INTELLIGENCE_PROPOSE)
    try:
        return store.propose_shared_intelligence(
            consortium_id=str(payload.consortium_id),
            context=context,
            entity_type=payload.entity_type,
            opaque_reference=payload.opaque_reference,
            pattern_code=payload.pattern_code,
            source_alert_id=str(payload.source_alert_id),
            expires_in_days=payload.expires_in_days,
        )
    except IntelligenceConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.get("/intelligence/indicators")
def list_shared_intelligence_proposals(
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.INTELLIGENCE_PROPOSE)
    return {
        "items": store.list_shared_intelligence_proposals(context.tenant_id),
        "can_approve": context.allows(Permission.INTELLIGENCE_APPROVE),
    }


@router.post("/intelligence/indicators/{indicator_id}/approve")
def approve_shared_intelligence(
    indicator_id: UUID,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.INTELLIGENCE_APPROVE)
    try:
        result = store.approve_shared_intelligence(
            tenant_id=context.tenant_id,
            indicator_id=str(indicator_id),
            actor_id=context.actor_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    if result is None:
        raise HTTPException(status_code=404, detail="Pending indicator not found")
    return result


@router.post("/intelligence/indicators/{indicator_id}/revoke")
def revoke_shared_intelligence(
    indicator_id: UUID,
    payload: SharedIndicatorRevocationInput,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.INTELLIGENCE_REVOKE)
    try:
        result = store.revoke_shared_intelligence(
            tenant_id=context.tenant_id,
            indicator_id=str(indicator_id),
            actor_id=context.actor_id,
            reason_code=payload.reason_code,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if result is None:
        raise HTTPException(status_code=404, detail="Indicator not found")
    return result


@router.post("/intelligence/query")
def query_shared_intelligence(
    payload: SharedIntelligenceQueryInput,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.INTELLIGENCE_QUERY)
    try:
        return store.query_shared_intelligence(
            consortium_id=str(payload.consortium_id),
            context=context,
            entity_type=payload.entity_type,
            opaque_reference=payload.opaque_reference,
            case_alert_id=str(payload.case_alert_id),
            purpose=payload.purpose,
        )
    except IntelligenceConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from None
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None


@router.get("/audit")
def list_tenant_audit(
    limit: int = Query(default=100, ge=1, le=250),
    offset: int = Query(default=0, ge=0, le=1000000),
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.AUDIT_READ)
    return store.list_audit_events(context.tenant_id, limit=limit, offset=offset)


@router.get("/events")
def list_events(
    limit: int = Query(default=100, ge=1, le=250),
    offset: int = Query(default=0, ge=0, le=1000000),
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.ALERT_READ)
    return store.list_events(context.tenant_id, limit=limit, offset=offset)


@router.get("/events/{event_id}")
def get_event(
    event_id: UUID,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.ALERT_READ)
    event = store.get_event(context.tenant_id, str(event_id))
    if event is None:
        # Same response for missing and other-tenant records avoids a cross-tenant oracle.
        raise HTTPException(status_code=404, detail="Event not found")
    return event


@router.get("/modules")
def list_available_modules(
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.TENANT_READ)
    enabled = store.enabled_modules(context.tenant_id)
    return {
        "modules": [
            {
                "key": "banking",
                "status": "enabled_for_evaluation" if "banking" in enabled else "not_entitled",
                "event_types": [
                    EventType.BANKING_TRANSACTION.value,
                    EventType.BANKING_ACCOUNT_ACTIVITY.value,
                ],
            },
            {
                "key": "network",
                "status": "enabled_for_evaluation" if "network" in enabled else "not_entitled",
                "capabilities": [
                    "beneficiary_fan_in",
                    "account_fan_out",
                    "shared_device_clusters",
                    "rapid_pass_through",
                ],
            },
            {
                "key": "telecom",
                "status": "enabled_for_evaluation" if "telecom" in enabled else "not_entitled",
                "event_types": [
                    EventType.TELECOM_SIM_CHANGE.value,
                    EventType.TELECOM_OTP_ACTIVITY.value,
                    EventType.TELECOM_MOBILE_MONEY.value,
                    EventType.TELECOM_TOP_UP.value,
                ],
                "capabilities": [
                    "sim_change_and_account_recovery_signals",
                    "otp_request_and_failure_bursts",
                    "mobile_money_velocity_and_recipient_patterns",
                    "airtime_and_wallet_top_up_velocity",
                ],
            },
            {
                "key": "phishing",
                "status": "enabled_for_evaluation" if "phishing" in enabled else "not_entitled",
                "event_types": [EventType.PHISHING_URL.value, EventType.PHISHING_EMAIL.value],
                "capabilities": [
                    "url_structure_analysis_without_fetching",
                    "protected_domain_lookalike_detection",
                    "safe_email_header_and_plain_text_analysis",
                    "attachment_metadata_only",
                ],
            },
            {
                "key": "enterprise",
                "status": "enabled_for_evaluation" if "enterprise" in enabled else "not_entitled",
                "event_types": [
                    EventType.ENTERPRISE_INVOICE_CHANGE.value,
                    EventType.ENTERPRISE_IDENTITY_ACTIVITY.value,
                    EventType.ENTERPRISE_VENDOR_CHANGE_REQUESTED.value,
                    EventType.ENTERPRISE_PAYMENT_INSTRUCTION_CHANGED.value,
                    EventType.ENTERPRISE_EMPLOYEE_REPORTED_THREAT.value,
                ],
                "capabilities": [
                    "business_email_compromise_signals",
                    "vendor_impersonation_and_new_vendor_risk",
                    "invoice_duplicate_and_payment_detail_change_signals",
                    "approval_chain_change_signals",
                    "employee_reported_threat_triage",
                ],
            },
        ],
        "tenant_id": context.tenant_id,
        "note": "Development entitlement only; this is not a production bank connector or approval.",
    }


@router.get("/assessments/{event_id}")
def get_assessment(
    event_id: UUID,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.ALERT_READ)
    assessment = store.get_assessment(context.tenant_id, str(event_id))
    if assessment is None:
        raise HTTPException(status_code=404, detail="Assessment not found")
    return assessment


@router.get("/assessments/{event_id}/network")
def get_network_assessment(
    event_id: UUID,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.ALERT_READ)
    assessment = store.get_assessment(
        context.tenant_id, str(event_id), module_key="network"
    )
    if assessment is None:
        raise HTTPException(status_code=404, detail="Network assessment not found")
    return assessment


@router.get("/assessments/{event_id}/telecom")
def get_telecom_assessment(
    event_id: UUID,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.ALERT_READ)
    assessment = store.get_assessment(
        context.tenant_id, str(event_id), module_key="telecom"
    )
    if assessment is None:
        raise HTTPException(status_code=404, detail="Telecom assessment not found")
    return assessment


@router.get("/assessments/{event_id}/phishing")
def get_phishing_assessment(
    event_id: UUID,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.ALERT_READ)
    assessment = store.get_assessment(
        context.tenant_id, str(event_id), module_key="phishing"
    )
    if assessment is None:
        raise HTTPException(status_code=404, detail="Phishing assessment not found")
    return assessment


@router.get("/assessments/{event_id}/enterprise")
def get_enterprise_assessment(
    event_id: UUID,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.ALERT_READ)
    assessment = store.get_assessment(
        context.tenant_id, str(event_id), module_key="enterprise"
    )
    if assessment is None:
        raise HTTPException(status_code=404, detail="Enterprise assessment not found")
    return assessment


@router.get("/network/overview")
def network_overview(
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.ALERT_READ)
    return store.network_overview(context.tenant_id)


@router.get("/network/relationships")
def network_relationships(
    limit: int = Query(default=100, ge=1, le=250),
    offset: int = Query(default=0, ge=0, le=1000000),
    relationship_type: str | None = Query(
        default=None,
        pattern="^(TRANSFER_TO|USED_DEVICE|USED_SESSION|VIA_AGENT|PAID_MERCHANT)$",
    ),
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.ALERT_READ)
    return store.list_network_relationships(
        context.tenant_id,
        limit=limit,
        offset=offset,
        relationship_type=relationship_type,
    )


@router.get("/network/entities/{node_id}")
def network_entity(
    node_id: str,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.ALERT_READ)
    if not re.fullmatch(r"[a-f0-9]{64}", node_id):
        raise HTTPException(status_code=404, detail="Network entity not found")
    entity = store.get_network_entity(context.tenant_id, node_id)
    if entity is None:
        raise HTTPException(status_code=404, detail="Network entity not found")
    return entity


@router.get("/alerts")
def list_alerts(
    limit: int = Query(default=100, ge=1, le=250),
    offset: int = Query(default=0, ge=0, le=1000000),
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.ALERT_READ)
    return store.list_alerts(context.tenant_id, limit=limit, offset=offset)


@router.get("/alerts/{alert_id}")
def get_alert(
    alert_id: UUID,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.ALERT_READ)
    alert = store.get_alert(context.tenant_id, str(alert_id))
    if alert is None:
        raise HTTPException(status_code=404, detail="Alert not found")
    return alert


@router.get("/alerts/{alert_id}/investigation")
def get_investigation_case(
    alert_id: UUID,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.ALERT_READ)
    case_file = store.get_investigation_case(context.tenant_id, str(alert_id))
    if case_file is None:
        raise HTTPException(status_code=404, detail="Investigation case not found")
    return case_file


@router.post("/alerts/{alert_id}/notes")
def add_investigation_note(
    alert_id: UUID,
    payload: CaseNoteInput,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.ALERT_REVIEW)
    try:
        note = store.add_case_note(
            tenant_id=context.tenant_id,
            alert_id=str(alert_id),
            actor_id=context.actor_id,
            note_text=payload.note_text,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if note is None:
        raise HTTPException(status_code=404, detail="Investigation case not found")
    return {
        "ok": True,
        "note": note,
        "message": "Case note recorded in the tenant audit trail.",
    }


@router.post("/alerts/{alert_id}/status")
def update_investigation_status(
    alert_id: UUID,
    payload: AlertStatusInput,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.ALERT_REVIEW)
    try:
        result = store.update_alert_status(
            tenant_id=context.tenant_id,
            alert_id=str(alert_id),
            actor_id=context.actor_id,
            new_status=payload.status,
            reason=payload.reason,
        )
    except InvalidAlertTransition as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None
    if result is None:
        raise HTTPException(status_code=404, detail="Investigation case not found")
    return {
        "ok": True,
        "transition": result,
        "case": store.get_investigation_case(context.tenant_id, str(alert_id)),
        "message": "Case status updated. No payment or account action was performed.",
    }


@router.post("/alerts/{alert_id}/feedback")
def review_alert(
    alert_id: UUID,
    payload: AlertFeedback,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.ALERT_REVIEW)
    if not store.review_alert(
        tenant_id=context.tenant_id,
        alert_id=str(alert_id),
        actor_id=context.actor_id,
        label=payload.label,
        note=payload.note,
    ):
        raise HTTPException(status_code=404, detail="Alert not found")
    return {
        "ok": True,
        "alert": store.get_alert(context.tenant_id, str(alert_id)),
        "message": "Human review recorded. No payment or account action was performed.",
    }
