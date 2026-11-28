from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from app.core.events import EventInput, EventType, bind_event_to_tenant
from app.core.tenant_store import TenantDataStore
from app.core.tenancy import Permission, TenantContext
from app.modules.base import ModuleKey
from app.modules.phishing import (
    MAX_EMAIL_BYTES,
    PhishingDetectionModule,
    analyse_email_features,
    analyse_url_features,
    canonical_domain,
)
from app.modules.registry import ModuleNotEnabledError
from app.tenant_api import (
    _require,
    get_authenticated_tenant,
    get_store,
    module_registry,
    phishing_module,
)


router = APIRouter(prefix="/api/v1/phishing", tags=["Phishing Shield"])


class UrlAnalysisInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    url: str = Field(min_length=8, max_length=4096)


class EmailAnalysisInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    eml_content: str = Field(min_length=1, max_length=262144)


class ProtectedDomainInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    domain: str = Field(min_length=4, max_length=253)


def _protected_domains(store: TenantDataStore, tenant_id: str) -> tuple[str, ...]:
    return tuple(
        row["domain"]
        for row in store.list_phishing_protected_domains(tenant_id)
    )


def _analyse_and_persist(
    *,
    context: TenantContext,
    store: TenantDataStore,
    event: EventInput,
):
    bound_event = bind_event_to_tenant(event, context=context)
    enabled = {
        ModuleKey(value)
        for value in store.enabled_modules(context.tenant_id)
        if value in {module.value for module in ModuleKey}
    }
    try:
        detection = module_registry.analyse(
            ModuleKey.PHISHING,
            bound_event,
            context=context,
            enabled_modules=enabled,
        )
    except ModuleNotEnabledError:
        raise HTTPException(
            status_code=403,
            detail="Phishing Shield is not enabled for this evaluation tenant.",
        ) from None

    try:
        duplicate, event_id = store.ingest_event(context, event, detection=detection)
    except PermissionError:
        raise HTTPException(status_code=403, detail="Tenant is not active") from None
    assessment = store.get_assessment(
        context.tenant_id, event_id, module_key="phishing"
    )
    return duplicate, event_id, assessment


@router.get("/protected-domains")
def list_protected_domains(
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.ALERT_READ)
    return {
        "items": store.list_phishing_protected_domains(context.tenant_id),
        "tenant_id": context.tenant_id,
        "note": "This list is private to the authenticated tenant and is used only for local lookalike analysis.",
    }


@router.post("/protected-domains", status_code=201)
def add_protected_domain(
    payload: ProtectedDomainInput,
    response: Response,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.PHISHING_POLICY_MANAGE)
    try:
        item = store.add_phishing_protected_domain(
            tenant_id=context.tenant_id,
            domain=payload.domain,
            actor_id=context.actor_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    return {"item": item, "message": "Protected domain saved for this tenant only."}


@router.delete("/protected-domains/{domain}")
def remove_protected_domain(
    domain: str,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.PHISHING_POLICY_MANAGE)
    try:
        removed = store.remove_phishing_protected_domain(
            tenant_id=context.tenant_id,
            domain=domain,
            actor_id=context.actor_id,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if not removed:
        raise HTTPException(status_code=404, detail="Protected domain not found")
    return {"ok": True, "domain": canonical_domain(domain)}


@router.post("/url/analyse", status_code=202)
def analyse_url(
    payload: UrlAnalysisInput,
    response: Response,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.EVENT_INGEST)
    domains = _protected_domains(store, context.tenant_id)
    try:
        features, observed_host = analyse_url_features(payload.url, domains)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    event = EventInput(
        event_id=uuid4(),
        event_type=EventType.PHISHING_URL,
        occurred_at=datetime.now(timezone.utc),
        source="phishing-url-api",
        attributes=features,
    )
    duplicate, event_id, assessment = _analyse_and_persist(
        context=context,
        store=store,
        event=event,
    )
    response.status_code = 200 if duplicate else 202
    return {
        "status": "duplicate" if duplicate else "analysed",
        "event_id": event_id,
        "observed_host": observed_host,
        "assessment": assessment,
        "privacy": {
            "raw_url_stored": False,
            "path_or_query_stored": False,
            "dns_lookup_performed": False,
            "url_fetched": False,
        },
        "decision_boundary": "Heuristic URL triage only. A finding is not confirmation that a site is malicious; a human reviewer must verify the evidence.",
    }


@router.post("/email/analyse", status_code=202)
def analyse_email(
    payload: EmailAnalysisInput,
    response: Response,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.EVENT_INGEST)
    if len(payload.eml_content.encode("utf-8", errors="replace")) > MAX_EMAIL_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Email sample exceeds the {MAX_EMAIL_BYTES}-byte evaluation limit.",
        )
    domains = _protected_domains(store, context.tenant_id)
    try:
        features = analyse_email_features(payload.eml_content, domains)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    event = EventInput(
        event_id=uuid4(),
        event_type=EventType.PHISHING_EMAIL,
        occurred_at=datetime.now(timezone.utc),
        source="phishing-email-api",
        attributes=features,
    )
    duplicate, event_id, assessment = _analyse_and_persist(
        context=context,
        store=store,
        event=event,
    )
    response.status_code = 200 if duplicate else 202
    return {
        "status": "duplicate" if duplicate else "analysed",
        "event_id": event_id,
        "assessment": assessment,
        "parsed_signals": {
            "url_count": features["url_count"],
            "attachment_count": features["attachment_count"],
            "authentication_failures_reported": sum(
                bool(features[key]) for key in ("spf_fail", "dkim_fail", "dmarc_fail")
            ),
            "reply_to_mismatch": features["reply_to_mismatch"],
            "brand_domain_mismatch": features["brand_domain_mismatch"],
        },
        "privacy": {
            "raw_email_stored": False,
            "email_body_stored": False,
            "attachment_content_extracted": False,
            "attachments_executed": False,
            "embedded_urls_fetched": False,
            "html_rendered": False,
        },
        "decision_boundary": "Email headers and limited plain-text metadata were parsed as untrusted input. Authentication results were not independently verified; a human reviewer must inspect the original message in an approved secure workflow.",
    }
