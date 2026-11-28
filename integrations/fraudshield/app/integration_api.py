from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from app.core.events import EventAttributes, EventInput, EventType, Scalar, bind_event_to_tenant
from app.core.network_worker import ensure_network_outbox, is_onboarded_bank
from app.core.tenancy import Permission, Role, TenantContext
from app.gateway import (
    ConnectorInactive,
    MAX_REQUEST_BYTES,
    NONCE_PATTERN,
    connector_secret_candidates,
    ensure_gateway_schema,
    get_active_connector,
    get_gateway_limit_policy,
    list_connectors,
    set_gateway_limit_policy,
    record_gateway_replay_attempt,
    verify_connector_signature,
    GatewayRateLimitExceeded,
    reserve_gateway_request,
    revoke_connector,
    timestamp_is_fresh,
)
from app.tenant_api import (
    _require,
    _validate_ingestion_attributes,
    banking_module,
    get_authenticated_tenant,
    get_store,
    module_registry,
)
from app.core.tenant_store import IdempotencyConflict, TenantDataStore
from app.modules.base import ModuleKey
from app.modules.registry import ModuleNotEnabledError


router = APIRouter(prefix="/api/v1/gateway", tags=["bank integration gateway"])

# Keep 14 ms of headroom for response serialisation and server scheduling.
# This is an application-side deadline, not an end-to-end network SLA.
GATEWAY_SCREENING_DEADLINE_MS = 186
_GATEWAY_EXECUTOR = ThreadPoolExecutor(
    max_workers=16, thread_name_prefix="fraudshield-gateway"
)
_GATEWAY_INFLIGHT = threading.BoundedSemaphore(32)


class GatewayCapacityExceeded(RuntimeError):
    """The bounded gateway worker pool is at capacity."""


def _submit_gateway_work(loop, function):
    if not _GATEWAY_INFLIGHT.acquire(blocking=False):
        raise GatewayCapacityExceeded("gateway screening capacity is full")
    try:
        future = loop.run_in_executor(_GATEWAY_EXECUTOR, function)
    except Exception:
        _GATEWAY_INFLIGHT.release()
        raise
    # A worker may finish after its HTTP caller has timed out. Keep its slot
    # reserved until the worker actually exits, preventing unbounded backlog.
    def _release_and_consume(finished):
        try:
            if not finished.cancelled():
                # A timed-out HTTP caller no longer awaits this future. Retrieve
                # any late exception to avoid an unhandled-future warning.
                finished.exception()
        except Exception:
            pass
        finally:
            _GATEWAY_INFLIGHT.release()

    future.add_done_callback(_release_and_consume)
    return future


def _remaining_gateway_seconds(started_at: float) -> float:
    elapsed_ms = (time.perf_counter() - started_at) * 1000
    return max(0.0, (GATEWAY_SCREENING_DEADLINE_MS - elapsed_ms) / 1000)


async def _run_gateway_work_with_deadline(started_at: float, function):
    remaining = _remaining_gateway_seconds(started_at)
    if remaining <= 0:
        raise asyncio.TimeoutError
    loop = asyncio.get_running_loop()
    future = _submit_gateway_work(loop, function)
    # Shield the worker: cancellation of the HTTP wait must not interrupt a
    # transaction write halfway through. The bank gets an UNKNOWN/REVIEW result;
    # a retry with the same event_id is idempotent if the write later commits.
    return await asyncio.wait_for(asyncio.shield(future), timeout=remaining)


def _screening_unavailable(
    response: Response,
    *,
    started_at: float,
    code: str,
    message: str,
):
    processing_ms = round((time.perf_counter() - started_at) * 1000, 3)
    response.status_code = 503
    response.headers["Cache-Control"] = "no-store"
    response.headers["Retry-After"] = "1"
    response.headers["X-FraudShield-Processing-Ms"] = f"{processing_ms:.3f}"
    response.headers["X-FraudShield-Latency-Budget"] = (
        "deadline" if code == "SCREENING_DEADLINE_EXCEEDED" else "unavailable"
    )
    response.headers["Server-Timing"] = f"fraudshield;dur={processing_ms:.3f}"
    # Never echo submitted fields, tenant metadata, credentials or partial
    # risk details when the backend cannot complete a trustworthy assessment.
    return {
        "status": "risk_unavailable",
        "code": code,
        "message": message,
        "transaction_action": "REVIEW_OR_RETRY_PER_BANK_POLICY",
        "retryable": True,
        "latency_target_ms": GATEWAY_SCREENING_DEADLINE_MS,
        "service_objective_ms": 200,
        "processing_ms": processing_ms,
        "risk_assessment": None,
    }



class GatewayLimitPolicyInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    requests_per_minute: int = Field(ge=1, le=1_000_000, strict=True)
    daily_quota: int = Field(ge=1, le=1_000_000_000, strict=True)


class GatewayEventPayload(BaseModel):
    """Bank event envelope; tenant and source identity are server-derived."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    event_id: UUID
    event_type: EventType
    occurred_at: datetime
    subject_ref: str | None = Field(
        default=None, min_length=8, max_length=128,
        pattern=r"^[A-Za-z][A-Za-z0-9._:-]{7,127}$",
    )
    correlation_id: UUID | None = None
    attributes: EventAttributes = Field(default_factory=dict)

    @field_validator("occurred_at")
    @classmethod
    def require_timezone_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None or value.utcoffset() is None:
            raise ValueError("occurred_at must include a timezone")
        return value.astimezone(timezone.utc)

class GatewayEventBatchPayload(BaseModel):
    """Bounded bank batch payload. Tenant and source are still server-derived."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    events: list[GatewayEventPayload] = Field(min_length=1, max_length=25)



def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail={"code": "GATEWAY_AUTHENTICATION_FAILED", "message": "Connector authentication failed."},
    )


async def _read_bounded_body(request: Request) -> bytes:
    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_REQUEST_BYTES:
                raise HTTPException(413, "Request body exceeds the bank gateway limit.")
        except ValueError:
            raise HTTPException(400, "Invalid Content-Length header.") from None

    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_REQUEST_BYTES:
            raise HTTPException(413, "Request body exceeds the bank gateway limit.")
        body.extend(chunk)
    if not body:
        raise HTTPException(400, "Request body is required.")
    return bytes(body)


def _parse_gateway_payload(raw_body: bytes) -> GatewayEventPayload:
    try:
        data = json.loads(raw_body.decode("utf-8"))
        return GatewayEventPayload.model_validate(data)
    except (UnicodeDecodeError, json.JSONDecodeError, ValidationError, ValueError):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_GATEWAY_EVENT",
                "message": "The signed body is not a valid, approved bank event envelope.",
            },
        ) from None


@router.get("/connectors")
def get_gateway_connectors(
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.INTEGRATION_MANAGE)
    ensure_gateway_schema(store)
    items = []
    for connector in list_connectors(store, context.tenant_id):
        # Fingerprints are verifier metadata and must never be returned by APIs.
        items.append({
            key: value for key, value in connector.items()
            if key not in {"active_secret_fingerprint", "next_secret_fingerprint"}
        })
    return {"items": items}


@router.post("/connectors/{connector_id}/revoke")
def revoke_gateway_connector(
    connector_id: str,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.INTEGRATION_MANAGE)
    ensure_gateway_schema(store)
    revoked = revoke_connector(
        store,
        tenant_id=context.tenant_id,
        connector_id=connector_id,
        actor_id=context.actor_id,
    )
    if not revoked:
        raise HTTPException(404, "Connector not found or already revoked.")
    return {
        "connector_id": connector_id,
        "status": "revoked",
        "message": "The connector has been revoked. Its HMAC secret must also be removed from the runtime secret manager.",
    }


@router.get("/limits")
def get_gateway_limits(
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    """Read only the authenticated tenant's gateway policy and effective limits."""
    _require(context, Permission.INTEGRATION_MANAGE)
    try:
        return get_gateway_limit_policy(store, context.tenant_id)
    except ValueError:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "GATEWAY_LIMIT_CONFIGURATION_INVALID",
                "message": "Gateway limit ceilings are not configured correctly.",
            },
        ) from None


@router.put("/limits")
def update_gateway_limits(
    payload: GatewayLimitPolicyInput,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    """Set limits for this tenant, never above the platform deployment ceilings."""
    _require(context, Permission.INTEGRATION_MANAGE)
    try:
        return set_gateway_limit_policy(
            store,
            tenant_id=context.tenant_id,
            actor_id=context.actor_id,
            requests_per_minute=payload.requests_per_minute,
            daily_quota=payload.daily_quota,
        )
    except ValueError as exc:
        message = str(exc)
        if "FRAUDSHIELD_GATEWAY_" in message:
            raise HTTPException(
                status_code=503,
                detail={
                    "code": "GATEWAY_LIMIT_CONFIGURATION_INVALID",
                    "message": "Gateway limit ceilings are not configured correctly.",
                },
            ) from None
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_GATEWAY_LIMIT_POLICY",
                "message": message,
            },
        ) from None


@router.post("/{connector_id}/events")
async def receive_signed_bank_event(
    connector_id: str,
    request: Request,
    response: Response,
    store: TenantDataStore = Depends(get_store),
):
    """Authenticate and screen a bank event within a bounded service-side budget."""
    started_at = time.perf_counter()
    if request.url.query:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "GATEWAY_QUERY_NOT_SUPPORTED",
                "message": "Query parameters are not supported on signed gateway requests.",
            },
        )

    try:
        connector = await _run_gateway_work_with_deadline(
            started_at, lambda: get_active_connector(store, connector_id)
        )
    except asyncio.TimeoutError:
        return _screening_unavailable(
            response,
            started_at=started_at,
            code="SCREENING_DEADLINE_EXCEEDED",
            message="Fraud screening did not complete within the gateway processing budget. No approval was issued.",
        )
    except GatewayCapacityExceeded:
        return _screening_unavailable(
            response,
            started_at=started_at,
            code="SCREENING_CAPACITY_EXCEEDED",
            message="Fraud screening capacity is temporarily full. No approval was issued.",
        )
    except sqlite3.OperationalError:
        return _screening_unavailable(
            response,
            started_at=started_at,
            code="SCREENING_STORAGE_UNAVAILABLE",
            message="Fraud screening storage is temporarily unavailable. No approval was issued.",
        )
    except Exception:
        return _screening_unavailable(
            response,
            started_at=started_at,
            code="SCREENING_UNAVAILABLE",
            message="Fraud screening is temporarily unavailable. No approval was issued.",
        )

    if connector is None:
        raise _unauthorized()

    secret_candidates = connector_secret_candidates(connector_id, connector)
    if not secret_candidates:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "CONNECTOR_SECRET_NOT_CONFIGURED",
                "message": "The connector secret is not available or does not match its recorded key version.",
            },
        )

    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise HTTPException(415, "The bank gateway accepts application/json only.")

    timestamp = request.headers.get("x-fraudshield-timestamp", "")
    nonce = request.headers.get("x-fraudshield-nonce", "")
    signature = request.headers.get("x-fraudshield-signature", "")
    if not timestamp_is_fresh(timestamp) or not NONCE_PATTERN.fullmatch(nonce):
        raise _unauthorized()

    remaining = _remaining_gateway_seconds(started_at)
    if remaining <= 0:
        return _screening_unavailable(
            response,
            started_at=started_at,
            code="SCREENING_DEADLINE_EXCEEDED",
            message="Fraud screening did not complete within the gateway processing budget. No approval was issued.",
        )
    try:
        raw_body = await asyncio.wait_for(
            _read_bounded_body(request), timeout=remaining
        )
    except asyncio.TimeoutError:
        return _screening_unavailable(
            response,
            started_at=started_at,
            code="SCREENING_DEADLINE_EXCEEDED",
            message="The signed transaction request was not received within the gateway processing budget. No approval was issued.",
        )

    key_version = verify_connector_signature(
        connector_id,
        connector,
        signature,
        method=request.method,
        path=request.url.path,
        timestamp=timestamp,
        nonce=nonce,
        body=raw_body,
    )
    if key_version is None:
        raise _unauthorized()

    payload = _parse_gateway_payload(raw_body)
    if payload.event_type.value not in connector["allowed_event_types"]:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "EVENT_TYPE_NOT_ENABLED",
                "message": "This connector is not enabled for the submitted event type.",
            },
        )

    # Both tenant and source are assigned from registered connector metadata;
    # neither is accepted from the bank's JSON body.
    try:
        event = EventInput(
            event_id=payload.event_id,
            event_type=payload.event_type,
            occurred_at=payload.occurred_at,
            source=connector["source_system"],
            subject_ref=payload.subject_ref,
            correlation_id=payload.correlation_id,
            attributes=payload.attributes,
        )
    except ValidationError:
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_MINIMISED_EVENT",
                "message": "The signed event contains invalid or disallowed minimised fields.",
            },
        ) from None
    _validate_ingestion_attributes(event)

    context = TenantContext(
        tenant_id=connector["tenant_id"],
        actor_id=f"connector:{connector_id}",
        roles=frozenset({Role.ANALYST}),
        auth_method="hmac-sha256",
    )

    def process_authenticated_transaction():
        quota_state = reserve_gateway_request(
            store,
            connector_id=connector_id,
            nonce=nonce,
            timestamp=int(timestamp),
            body=raw_body,
            key_version=key_version,
        )
        if quota_state is None:
            record_gateway_replay_attempt(
                store,
                tenant_id=context.tenant_id,
                connector_id=connector_id,
                event_id=str(event.event_id),
                nonce=nonce,
                body=raw_body,
            )
            return {"replay": True}

        detection = None
        if event.event_type in banking_module.supported_event_types:
            enabled = {
                ModuleKey(key)
                for key in store.enabled_modules(context.tenant_id)
                if key in {module.value for module in ModuleKey}
            }
            try:
                from app.core.events import bind_event_to_tenant

                detection = module_registry.analyse(
                    ModuleKey.BANKING,
                    bind_event_to_tenant(event, context=context),
                    context=context,
                    enabled_modules=enabled,
                )
            except ModuleNotEnabledError:
                detection = None

        bank_tenant = is_onboarded_bank(store, context.tenant_id)
        defer_network = bank_tenant and event.event_type in {
            EventType.BANKING_TRANSACTION,
            EventType.BANKING_ACCOUNT_ACTIVITY,
        }
        if defer_network:
            # The event and its durable graph-analysis job are committed together.
            ensure_network_outbox(store)

        duplicate, event_id = store.ingest_event(
            context,
            event,
            detection=detection,
            defer_network_analysis=defer_network,
            gateway_connector_id=connector_id,
            gateway_key_version=key_version,
        )
        banking_assessment = store.get_assessment(
            context.tenant_id, event_id, module_key="banking"
        )
        network_assessment = (
            None
            if defer_network
            else store.get_assessment(
                context.tenant_id, event_id, module_key="network"
            )
        )
        return {
            "replay": False,
            "quota_state": quota_state,
            "duplicate": duplicate,
            "event_id": event_id,
            "defer_network": defer_network,
            "banking_assessment": banking_assessment,
            "network_assessment": network_assessment,
        }

    try:
        result = await _run_gateway_work_with_deadline(
            started_at, process_authenticated_transaction
        )
    except asyncio.TimeoutError:
        return _screening_unavailable(
            response,
            started_at=started_at,
            code="SCREENING_DEADLINE_EXCEEDED",
            message="Fraud screening did not complete within the gateway processing budget. No approval was issued.",
        )
    except GatewayCapacityExceeded:
        return _screening_unavailable(
            response,
            started_at=started_at,
            code="SCREENING_CAPACITY_EXCEEDED",
            message="Fraud screening capacity is temporarily full. No approval was issued.",
        )
    except GatewayRateLimitExceeded as exc:
        error_code = (
            "GATEWAY_DAILY_QUOTA_EXCEEDED"
            if exc.scope == "daily"
            else "GATEWAY_RATE_LIMIT_EXCEEDED"
        )
        detail = {
            "code": error_code,
            "scope": exc.scope,
            "limit": exc.limit,
            "retry_after_seconds": exc.retry_after_seconds,
            "message": "This bank tenant has reached its configured gateway request limit.",
        }
        if exc.reset_at:
            detail["resets_at"] = exc.reset_at
        raise HTTPException(
            status_code=429,
            detail=detail,
            headers={
                "Retry-After": str(exc.retry_after_seconds),
                "X-FraudShield-RateLimit-Scope": exc.scope,
            },
        ) from None
    except ConnectorInactive:
        raise _unauthorized() from None
    except IdempotencyConflict:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "EVENT_ID_CONFLICT",
                "message": "event_id already exists for a different payload in this tenant.",
            },
        ) from None
    except PermissionError:
        raise HTTPException(
            status_code=403,
            detail="The destination tenant is not active or is not authorised.",
        ) from None
    except ValueError:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "GATEWAY_LIMIT_CONFIGURATION_INVALID",
                "message": "Gateway request limits are not configured correctly.",
            },
        ) from None
    except sqlite3.OperationalError:
        return _screening_unavailable(
            response,
            started_at=started_at,
            code="SCREENING_STORAGE_UNAVAILABLE",
            message="Transaction history could not be committed. No approval was issued.",
        )
    except Exception:
        # Bank-facing gateway must not leak unexpected backend exception text,
        # internal paths, SQL details or partially completed risk evidence.
        return _screening_unavailable(
            response,
            started_at=started_at,
            code="SCREENING_UNAVAILABLE",
            message="Fraud screening is temporarily unavailable. No approval was issued.",
        )

    # Treat scheduler/response-path delay as a timeout too. Never return a
    # successful assessment after the configured processing window.
    if _remaining_gateway_seconds(started_at) <= 0:
        return _screening_unavailable(
            response,
            started_at=started_at,
            code="SCREENING_DEADLINE_EXCEEDED",
            message="Fraud screening did not complete within the gateway processing budget. No approval was issued.",
        )

    if result["replay"]:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "GATEWAY_REPLAY_DETECTED",
                "message": "This connector nonce has already been used.",
            },
        )

    quota_state = result["quota_state"]
    duplicate = result["duplicate"]
    event_id = result["event_id"]
    defer_network = result["defer_network"]
    processing_ms = round((time.perf_counter() - started_at) * 1000, 3)

    response.status_code = 200 if duplicate else 202
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-FraudShield-Processing-Ms"] = f"{processing_ms:.3f}"
    response.headers["X-FraudShield-Latency-Budget"] = (
        "met" if processing_ms <= GATEWAY_SCREENING_DEADLINE_MS else "exceeded"
    )
    response.headers["Server-Timing"] = f"fraudshield;dur={processing_ms:.3f}"
    response.headers["X-FraudShield-RateLimit-Minute"] = str(quota_state["requests_per_minute"])
    response.headers["X-FraudShield-RateLimit-Remaining-Minute"] = str(quota_state["remaining_per_minute"])
    response.headers["X-FraudShield-Quota-Daily"] = str(quota_state["daily_quota"])
    response.headers["X-FraudShield-Quota-Remaining-Daily"] = str(quota_state["remaining_daily"])
    response.headers["X-FraudShield-RateLimit-Window"] = "utc_minute"
    response.headers["X-FraudShield-Quota-Resets-At"] = quota_state["daily_resets_at"]

    return {
        "status": "duplicate" if duplicate else "accepted",
        "event_id": event_id,
        "tenant_id": context.tenant_id,
        "source_system": connector["source_system"],
        "assessment": result["banking_assessment"],
        "network_assessment": result["network_assessment"],
        "network_analysis_status": "deferred_background" if defer_network else "synchronous",
        "processing_ms": processing_ms,
        "latency_target_ms": GATEWAY_SCREENING_DEADLINE_MS,
        "service_objective_ms": 200,
        "latency_budget_status": "met" if processing_ms <= GATEWAY_SCREENING_DEADLINE_MS else "exceeded",
        "rate_limits": {
            "requests_per_utc_minute": quota_state["requests_per_minute"],
            "remaining_this_minute": quota_state["remaining_per_minute"],
            "daily_quota_utc": quota_state["daily_quota"],
            "remaining_today": quota_state["remaining_daily"],
            "daily_resets_at": quota_state["daily_resets_at"],
        },
        "gateway": {
            "connector_id": connector_id,
            "signature_scheme": "HMAC-SHA256 v1",
            "timestamp_window_seconds": 300,
            "nonce_replay_protection": True,
            "tenant_binding": "server_registered_connector",
        },
        "decision_boundary": (
            "The gateway returns an advisory Banking Shield assessment after the minimised "
            "transaction event and its history record are committed. The bank must apply its "
            "own authorised transaction policy; Fraud Shield does not approve, reject, hold, "
            "reverse or execute a payment."
        ),
    }


@router.post("/{connector_id}/events/batch")
async def receive_signed_bank_event_batch(
    connector_id: str,
    request: Request,
    response: Response,
    store: TenantDataStore = Depends(get_store),
):
    """Accept up to 25 bank events in one signed request and one event-store commit."""
    started_at = time.perf_counter()
    if request.url.query:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "GATEWAY_QUERY_NOT_SUPPORTED",
                "message": "Query parameters are not supported on signed gateway requests.",
            },
        )

    try:
        connector = await _run_gateway_work_with_deadline(
            started_at, lambda: get_active_connector(store, connector_id)
        )
    except asyncio.TimeoutError:
        return _screening_unavailable(
            response, started_at=started_at, code="SCREENING_DEADLINE_EXCEEDED",
            message="Fraud screening did not complete within the gateway processing budget. No approval was issued.",
        )
    except GatewayCapacityExceeded:
        return _screening_unavailable(
            response, started_at=started_at, code="SCREENING_CAPACITY_EXCEEDED",
            message="Fraud screening capacity is temporarily full. No approval was issued.",
        )
    except sqlite3.OperationalError:
        return _screening_unavailable(
            response, started_at=started_at, code="SCREENING_STORAGE_UNAVAILABLE",
            message="Fraud screening storage is temporarily unavailable. No approval was issued.",
        )
    except Exception:
        return _screening_unavailable(
            response, started_at=started_at, code="SCREENING_UNAVAILABLE",
            message="Fraud screening is temporarily unavailable. No approval was issued.",
        )

    if connector is None:
        raise _unauthorized()
    secret_candidates = connector_secret_candidates(connector_id, connector)
    if not secret_candidates:
        raise HTTPException(
            status_code=503,
            detail={
                "code": "CONNECTOR_SECRET_NOT_CONFIGURED",
                "message": "The connector secret is not available or does not match its recorded key version.",
            },
        )

    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type != "application/json":
        raise HTTPException(415, "The bank gateway accepts application/json only.")

    timestamp = request.headers.get("x-fraudshield-timestamp", "")
    nonce = request.headers.get("x-fraudshield-nonce", "")
    signature = request.headers.get("x-fraudshield-signature", "")
    if not timestamp_is_fresh(timestamp) or not NONCE_PATTERN.fullmatch(nonce):
        raise _unauthorized()

    remaining = _remaining_gateway_seconds(started_at)
    if remaining <= 0:
        return _screening_unavailable(
            response, started_at=started_at, code="SCREENING_DEADLINE_EXCEEDED",
            message="Fraud screening did not complete within the gateway processing budget. No approval was issued.",
        )
    try:
        raw_body = await asyncio.wait_for(_read_bounded_body(request), timeout=remaining)
    except asyncio.TimeoutError:
        return _screening_unavailable(
            response, started_at=started_at, code="SCREENING_DEADLINE_EXCEEDED",
            message="The signed batch request was not received within the gateway processing budget. No approval was issued.",
        )

    key_version = verify_connector_signature(
        connector_id, connector, signature,
        method=request.method, path=request.url.path,
        timestamp=timestamp, nonce=nonce, body=raw_body,
    )
    if key_version is None:
        raise _unauthorized()

    try:
        data = json.loads(raw_body.decode("utf-8"))
        batch_payload = GatewayEventBatchPayload.model_validate(data)
    except (UnicodeDecodeError, json.JSONDecodeError, ValidationError, ValueError):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_GATEWAY_BATCH",
                "message": "The signed body must contain an events array with 1–25 approved bank events.",
            },
        ) from None

    submitted_ids = [str(item.event_id) for item in batch_payload.events]
    if len(submitted_ids) != len(set(submitted_ids)):
        raise HTTPException(
            status_code=422,
            detail={
                "code": "DUPLICATE_EVENT_ID_IN_BATCH",
                "message": "A batch must not contain the same event_id more than once.",
            },
        )

    events: list[EventInput] = []
    for item in batch_payload.events:
        if item.event_type not in {
            EventType.BANKING_TRANSACTION,
            EventType.BANKING_ACCOUNT_ACTIVITY,
        } or item.event_type.value not in connector["allowed_event_types"]:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "EVENT_TYPE_NOT_ENABLED",
                    "message": "Every event in the batch must use an event type enabled for this connector.",
                },
            )
        try:
            event = EventInput(
                event_id=item.event_id,
                event_type=item.event_type,
                occurred_at=item.occurred_at,
                source=connector["source_system"],
                subject_ref=item.subject_ref,
                correlation_id=item.correlation_id,
                attributes=item.attributes,
            )
        except ValidationError:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "INVALID_MINIMISED_EVENT",
                    "message": "An event in the batch contains invalid or disallowed minimised fields.",
                },
            ) from None
        _validate_ingestion_attributes(event)
        events.append(event)

    context = TenantContext(
        tenant_id=connector["tenant_id"],
        actor_id=f"connector:{connector_id}",
        roles=frozenset({Role.ANALYST}),
        auth_method="hmac-sha256",
    )

    if not is_onboarded_bank(store, context.tenant_id):
        raise HTTPException(
            status_code=409,
            detail={
                "code": "BANK_BATCH_REQUIRES_ONBOARDING",
                "message": "Batch ingestion is available to bank tenants admitted to sandbox or approved onboarding.",
            },
        )
    ensure_network_outbox(store)
    batch_id = str(uuid4())

    def process_authenticated_batch():
        quota_state = reserve_gateway_request(
            store,
            connector_id=connector_id,
            nonce=nonce,
            timestamp=int(timestamp),
            body=raw_body,
            key_version=key_version,
        )
        if quota_state is None:
            record_gateway_replay_attempt(
                store,
                tenant_id=context.tenant_id,
                connector_id=connector_id,
                event_id=f"batch:{batch_id}",
                nonce=nonce,
                body=raw_body,
            )
            return {"replay": True}

        enabled = {
            ModuleKey(key)
            for key in store.enabled_modules(context.tenant_id)
            if key in {module.value for module in ModuleKey}
        }
        records = []
        for event in events:
            try:
                detection = module_registry.analyse(
                    ModuleKey.BANKING,
                    bind_event_to_tenant(event, context=context),
                    context=context,
                    enabled_modules=enabled,
                )
            except ModuleNotEnabledError:
                detection = None
            records.append((event, detection))

        ingest_results = store.ingest_events_batch(
            context,
            records,
            gateway_connector_id=connector_id,
            gateway_key_version=key_version,
            defer_network_analysis=True,
            max_batch_size=25,
        )
        assessments = store.get_assessments_batch(
            context.tenant_id,
            [item["event_id"] for item in ingest_results],
            module_key="banking",
        )
        results = [
            {
                "event_id": item["event_id"],
                "status": "duplicate" if item["duplicate"] else "accepted",
                "assessment": assessments.get(item["event_id"]),
                "network_analysis_status": "deferred_background",
            }
            for item in ingest_results
        ]
        return {
            "replay": False,
            "quota_state": quota_state,
            "results": results,
            "accepted_count": sum(1 for item in results if item["status"] == "accepted"),
            "duplicate_count": sum(1 for item in results if item["status"] == "duplicate"),
        }

    try:
        result = await _run_gateway_work_with_deadline(
            started_at, process_authenticated_batch
        )
    except asyncio.TimeoutError:
        return _screening_unavailable(
            response, started_at=started_at, code="SCREENING_DEADLINE_EXCEEDED",
            message="Fraud screening did not complete within the gateway processing budget. No approval was issued.",
        )
    except GatewayCapacityExceeded:
        return _screening_unavailable(
            response, started_at=started_at, code="SCREENING_CAPACITY_EXCEEDED",
            message="Fraud screening capacity is temporarily full. No approval was issued.",
        )
    except GatewayRateLimitExceeded as exc:
        error_code = (
            "GATEWAY_DAILY_QUOTA_EXCEEDED"
            if exc.scope == "daily"
            else "GATEWAY_RATE_LIMIT_EXCEEDED"
        )
        detail = {
            "code": error_code,
            "scope": exc.scope,
            "limit": exc.limit,
            "retry_after_seconds": exc.retry_after_seconds,
            "message": "This bank tenant has reached its configured gateway request limit.",
        }
        if exc.reset_at:
            detail["resets_at"] = exc.reset_at
        raise HTTPException(
            status_code=429,
            detail=detail,
            headers={
                "Retry-After": str(exc.retry_after_seconds),
                "X-FraudShield-RateLimit-Scope": exc.scope,
            },
        ) from None
    except ConnectorInactive:
        raise _unauthorized() from None
    except IdempotencyConflict:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "EVENT_ID_CONFLICT",
                "message": "An event_id in the batch already exists with a different payload. No batch events were committed.",
            },
        ) from None
    except PermissionError:
        raise HTTPException(
            status_code=403,
            detail="The destination tenant is not active or is not authorised.",
        ) from None
    except ValueError as exc:
        # Internal configuration/programming errors are not exposed to the bank.
        raise HTTPException(
            status_code=422,
            detail={
                "code": "INVALID_GATEWAY_BATCH",
                "message": "The batch could not be accepted because its event contract is invalid.",
            },
        ) from None
    except sqlite3.OperationalError:
        return _screening_unavailable(
            response, started_at=started_at, code="SCREENING_STORAGE_UNAVAILABLE",
            message="The event batch could not be committed. No approval was issued.",
        )
    except Exception:
        return _screening_unavailable(
            response, started_at=started_at, code="SCREENING_UNAVAILABLE",
            message="Fraud screening is temporarily unavailable. No approval was issued.",
        )

    if _remaining_gateway_seconds(started_at) <= 0:
        return _screening_unavailable(
            response, started_at=started_at, code="SCREENING_DEADLINE_EXCEEDED",
            message="Fraud screening did not complete within the gateway processing budget. No approval was issued.",
        )
    if result["replay"]:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "GATEWAY_REPLAY_DETECTED",
                "message": "This connector nonce has already been used.",
            },
        )

    processing_ms = round((time.perf_counter() - started_at) * 1000, 3)
    accepted_count = result["accepted_count"]
    duplicate_count = result["duplicate_count"]
    batch_status = "accepted" if accepted_count else "duplicate"
    response.status_code = 202 if accepted_count else 200
    response.headers["Cache-Control"] = "no-store"
    response.headers["X-FraudShield-Processing-Ms"] = f"{processing_ms:.3f}"
    response.headers["X-FraudShield-Latency-Budget"] = (
        "met" if processing_ms <= GATEWAY_SCREENING_DEADLINE_MS else "exceeded"
    )
    response.headers["Server-Timing"] = f"fraudshield;dur={processing_ms:.3f}"
    response.headers["X-FraudShield-RateLimit-Minute"] = str(result["quota_state"]["requests_per_minute"])
    response.headers["X-FraudShield-RateLimit-Remaining-Minute"] = str(result["quota_state"]["remaining_per_minute"])
    response.headers["X-FraudShield-Quota-Daily"] = str(result["quota_state"]["daily_quota"])
    response.headers["X-FraudShield-Quota-Remaining-Daily"] = str(result["quota_state"]["remaining_daily"])

    return {
        "status": batch_status,
        "batch_id": batch_id,
        "tenant_id": context.tenant_id,
        "source_system": connector["source_system"],
        "batch_size": len(events),
        "accepted_count": accepted_count,
        "duplicate_count": duplicate_count,
        "results": result["results"],
        "network_analysis_status": "deferred_background",
        "processing_ms": processing_ms,
        "latency_target_ms": GATEWAY_SCREENING_DEADLINE_MS,
        "service_objective_ms": 200,
        "latency_budget_status": "met" if processing_ms <= GATEWAY_SCREENING_DEADLINE_MS else "exceeded",
        "rate_limits": {
            "requests_per_utc_minute": result["quota_state"]["requests_per_minute"],
            "remaining_this_minute": result["quota_state"]["remaining_per_minute"],
            "daily_quota_utc": result["quota_state"]["daily_quota"],
            "remaining_today": result["quota_state"]["remaining_daily"],
            "daily_resets_at": result["quota_state"]["daily_resets_at"],
        },
        "gateway": {
            "connector_id": connector_id,
            "signature_scheme": "HMAC-SHA256 v1",
            "timestamp_window_seconds": 300,
            "nonce_replay_protection": True,
            "tenant_binding": "server_registered_connector",
        },
        "decision_boundary": (
            "Each event receives an advisory Banking Shield assessment after the entire "
            "batch and its network-analysis jobs are committed atomically. The bank applies "
            "its own authorised transaction policy; Fraud Shield does not approve, reject, "
            "hold, reverse or execute payments."
        ),
    }
