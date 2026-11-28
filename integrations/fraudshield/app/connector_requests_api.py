from __future__ import annotations

import json
import os
import secrets
import sqlite3
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictInt, field_validator

from app.core.tenancy import Permission, Role, TenantContext
from app.gateway import (
    ALLOWED_BANK_EVENT_TYPES,
    CONNECTOR_ID_PATTERN,
    SOURCE_SYSTEM_PATTERN,
    connector_secrets,
    connector_secret_candidates,
    gateway_secret_fingerprint,
    prepare_gateway_secret_rotation,
    finalize_gateway_secret_rotation,
    ensure_gateway_schema,
    get_active_connector,
    list_all_connectors,
    list_connectors,
    register_connector,
    renew_gateway_connector,
    revoke_connector,
    secret_environment_name,
    next_secret_environment_name,
)
from app.tenant_api import _require, get_authenticated_tenant, get_store
from app.core.tenant_store import TenantDataStore


router = APIRouter(prefix="/api/v1", tags=["bank gateway connector requests"])
REQUEST_STATUSES = frozenset({"requested", "approved_pending_provisioning", "rejected"})


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _require_bank_admin(context: TenantContext) -> None:
    _require(context, Permission.INTEGRATION_MANAGE)
    if Role.TENANT_ADMIN not in context.roles:
        raise HTTPException(status_code=403, detail="Bank tenant administrator permission required")


def _require_platform_admin(context: TenantContext) -> None:
    _require(context, Permission.TENANT_MANAGE)
    if Role.PLATFORM_ADMIN not in context.roles:
        raise HTTPException(status_code=403, detail="Platform administrator permission required")


class GatewayConnectorRequestInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    connector_id: str = Field(min_length=3, max_length=64, pattern=CONNECTOR_ID_PATTERN.pattern)
    label: str = Field(min_length=2, max_length=100)
    source_system: str = Field(min_length=2, max_length=80, pattern=SOURCE_SYSTEM_PATTERN.pattern)
    allowed_event_types: list[str] = Field(
        default_factory=lambda: sorted(ALLOWED_BANK_EVENT_TYPES),
        min_length=1,
        max_length=2,
    )

    @field_validator("allowed_event_types")
    @classmethod
    def validate_event_types(cls, values: list[str]) -> list[str]:
        if len(set(values)) != len(values):
            raise ValueError("allowed_event_types must not contain duplicates")
        if any(value not in ALLOWED_BANK_EVENT_TYPES for value in values):
            raise ValueError("only approved banking event types may be requested")
        return sorted(values)


class GatewayConnectorDecisionInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    decision: str = Field(pattern=r"^(approve|reject)$")
    review_note: str = Field(default="", max_length=1000)


class GatewayConnectorRenewalInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    validity_days: StrictInt = Field(default=90, ge=1, le=365)
    review_note: str = Field(default="", max_length=1000)


class GatewayConnectorRevocationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    review_note: str = Field(min_length=5, max_length=1000)


class GatewayConnectorRotationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    overlap_minutes: StrictInt = Field(default=1440, ge=5, le=1440)
    review_note: str = Field(min_length=5, max_length=1000)


class GatewayConnectorRotationFinalizeInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)

    bank_adapter_confirmed: StrictBool = False
    review_note: str = Field(min_length=5, max_length=1000)



@router.post("/bank/gateway-connector-requests", status_code=201)
def create_bank_gateway_connector_request(
    payload: GatewayConnectorRequestInput,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    """Let a bank administrator request connector metadata; never issue its secret."""
    _require_bank_admin(context)
    ensure_gateway_schema(store)
    request_id = str(uuid4())
    now = _now()
    connection = store.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        tenant = connection.execute(
            "SELECT status FROM enterprise_tenants WHERE tenant_id=?",
            (context.tenant_id,),
        ).fetchone()
        if tenant is None or tenant["status"] != "active":
            raise HTTPException(status_code=403, detail="The bank tenant is not active.")
        existing = connection.execute(
            "SELECT 1 FROM enterprise_integration_connectors WHERE connector_id=?",
            (payload.connector_id,),
        ).fetchone()
        if existing:
            raise HTTPException(status_code=409, detail="This connector ID is already registered.")
        connection.execute(
            """
            INSERT INTO enterprise_gateway_connector_requests(
                request_id, tenant_id, connector_id, label, source_system,
                allowed_event_types_json, status, requested_by, requested_at
            ) VALUES(?, ?, ?, ?, ?, ?, 'requested', ?, ?)
            """,
            (
                request_id, context.tenant_id, payload.connector_id, payload.label,
                payload.source_system, json.dumps(payload.allowed_event_types),
                context.actor_id, now,
            ),
        )
        connection.execute(
            """
            INSERT INTO enterprise_tenant_audit(
                tenant_id, actor_id, action, entity_ref, occurred_at, details_json
            ) VALUES(?, ?, 'GATEWAY_CONNECTOR_REQUESTED', ?, ?, ?)
            """,
            (
                context.tenant_id, context.actor_id, request_id, now,
                json.dumps({
                    "connector_id": payload.connector_id,
                    "source_system": payload.source_system,
                    "allowed_event_types": payload.allowed_event_types,
                }, sort_keys=True),
            ),
        )
        connection.commit()
    except sqlite3.IntegrityError:
        if connection.in_transaction:
            connection.rollback()
        raise HTTPException(
            status_code=409,
            detail="A request already exists for this connector ID.",
        ) from None
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()

    return {
        "request_id": request_id,
        "connector_id": payload.connector_id,
        "status": "requested",
        "requested_at": now,
        "message": (
            "Connector request submitted for Fraud Shield review. "
            "No connector or HMAC secret has been created."
        ),
    }


@router.get("/bank/gateway-connector-requests")
def list_bank_gateway_connector_requests(
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    """Return only connector requests owned by the authenticated bank tenant."""
    _require_bank_admin(context)
    ensure_gateway_schema(store)
    now = _now()
    connection = store.connect()
    try:
        rows = connection.execute(
            """
            SELECT r.request_id, r.connector_id, r.label, r.source_system,
                   r.allowed_event_types_json, r.status, r.requested_by, r.requested_at,
                   r.reviewed_at, r.review_note, c.status AS registered_status,
                   s.expires_at
            FROM enterprise_gateway_connector_requests r
            LEFT JOIN enterprise_integration_connectors c
              ON c.connector_id=r.connector_id AND c.tenant_id=r.tenant_id
            LEFT JOIN enterprise_gateway_connector_security s
              ON s.connector_id=c.connector_id AND s.tenant_id=c.tenant_id
            WHERE r.tenant_id=?
            ORDER BY r.requested_at DESC, r.request_id
            """,
            (context.tenant_id,),
        ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["allowed_event_types"] = json.loads(item.pop("allowed_event_types_json"))
            item["request_status"] = item["status"]
            registered_status = item["registered_status"]
            if registered_status == "revoked":
                item["status"] = "revoked"
            elif registered_status == "active" and item["expires_at"] and item["expires_at"] <= now:
                item["status"] = "expired"
            elif registered_status == "active":
                item["status"] = "provisioned"
            item["provisioned"] = registered_status is not None
            item["provisioning_status"] = "provisioned" if item["provisioned"] else "pending"
            items.append(item)
        return {"items": items, "count": len(items)}
    finally:
        connection.close()


@router.get("/platform/gateway-connector-requests")
def list_platform_gateway_connector_requests(
    status: str | None = None,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    """Platform-only queue of bank connector requests across all tenants."""
    _require_platform_admin(context)
    ensure_gateway_schema(store)
    allowed_statuses = REQUEST_STATUSES | {"provisioned", "expired", "revoked"}
    if status is not None and status not in allowed_statuses:
        raise HTTPException(status_code=422, detail="Unsupported connector request status.")
    now = _now()
    base_query = """
        SELECT r.request_id, r.tenant_id, t.display_name AS tenant_display_name,
               r.connector_id, r.label, r.source_system, r.allowed_event_types_json,
               r.status, r.requested_by, r.requested_at, r.reviewed_by,
               r.reviewed_at, r.review_note, c.status AS registered_status,
               s.expires_at
        FROM enterprise_gateway_connector_requests r
        JOIN enterprise_tenants t ON t.tenant_id=r.tenant_id
        LEFT JOIN enterprise_integration_connectors c
          ON c.connector_id=r.connector_id AND c.tenant_id=r.tenant_id
        LEFT JOIN enterprise_gateway_connector_security s
          ON s.connector_id=c.connector_id AND s.tenant_id=c.tenant_id
    """
    connection = store.connect()
    try:
        if status == "provisioned":
            rows = connection.execute(
                base_query + """
                WHERE c.connector_id IS NOT NULL AND c.status='active'
                  AND (s.expires_at IS NULL OR s.expires_at>?)
                ORDER BY r.requested_at DESC, r.request_id LIMIT 500
                """,
                (now,),
            ).fetchall()
        elif status == "expired":
            rows = connection.execute(
                base_query + """
                WHERE c.connector_id IS NOT NULL AND c.status='active'
                  AND s.expires_at IS NOT NULL AND s.expires_at<=?
                ORDER BY r.requested_at DESC, r.request_id LIMIT 500
                """,
                (now,),
            ).fetchall()
        elif status == "revoked":
            rows = connection.execute(
                base_query + """
                WHERE c.connector_id IS NOT NULL AND c.status='revoked'
                ORDER BY r.requested_at DESC, r.request_id LIMIT 500
                """
            ).fetchall()
        elif status is not None:
            rows = connection.execute(
                base_query + """
                WHERE r.status=?
                ORDER BY r.requested_at DESC, r.request_id LIMIT 500
                """,
                (status,),
            ).fetchall()
        else:
            rows = connection.execute(
                base_query + """
                ORDER BY CASE
                    WHEN r.status='requested' THEN 0
                    WHEN r.status='approved_pending_provisioning' AND c.connector_id IS NULL THEN 1
                    ELSE 2
                END,
                r.requested_at DESC, r.request_id
                LIMIT 500
                """
            ).fetchall()

        items = []
        for row in rows:
            item = dict(row)
            item["allowed_event_types"] = json.loads(item.pop("allowed_event_types_json"))
            item["request_status"] = item["status"]
            registered_status = item["registered_status"]
            if registered_status == "revoked":
                item["status"] = "revoked"
            elif registered_status == "active" and item["expires_at"] and item["expires_at"] <= now:
                item["status"] = "expired"
            elif registered_status == "active":
                item["status"] = "provisioned"
            item["provisioned"] = registered_status is not None
            item["provisioning_status"] = "provisioned" if item["provisioned"] else "pending"
            items.append(item)
        return {"items": items, "count": len(items)}
    finally:
        connection.close()


@router.post("/platform/gateway-connector-requests/{request_id}/decision")
def decide_platform_gateway_connector_request(
    request_id: str,
    payload: GatewayConnectorDecisionInput,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    """Approve connector metadata for a separate provisioning action or reject it."""
    _require_platform_admin(context)
    ensure_gateway_schema(store)
    now = _now()
    connection = store.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        request = connection.execute(
            """
            SELECT tenant_id, connector_id, source_system, allowed_event_types_json, status
            FROM enterprise_gateway_connector_requests
            WHERE request_id=?
            """,
            (request_id,),
        ).fetchone()
        if request is None:
            raise HTTPException(status_code=404, detail="Connector request not found.")
        if request["status"] != "requested":
            raise HTTPException(status_code=409, detail="This connector request has already been reviewed.")
        if payload.decision == "approve":
            existing = connection.execute(
                "SELECT 1 FROM enterprise_integration_connectors WHERE connector_id=?",
                (request["connector_id"],),
            ).fetchone()
            if existing:
                raise HTTPException(
                    status_code=409,
                    detail="The connector ID has since been registered; review cannot approve this request.",
                )
            new_status = "approved_pending_provisioning"
            action = "GATEWAY_CONNECTOR_REQUEST_APPROVED"
        else:
            new_status = "rejected"
            action = "GATEWAY_CONNECTOR_REQUEST_REJECTED"
        connection.execute(
            """
            UPDATE enterprise_gateway_connector_requests
            SET status=?, reviewed_by=?, reviewed_at=?, review_note=?
            WHERE request_id=? AND status='requested'
            """,
            (new_status, context.actor_id, now, payload.review_note, request_id),
        )
        connection.execute(
            """
            INSERT INTO enterprise_tenant_audit(
                tenant_id, actor_id, action, entity_ref, occurred_at, details_json
            ) VALUES(?, ?, ?, ?, ?, ?)
            """,
            (
                request["tenant_id"], context.actor_id, action, request_id, now,
                json.dumps({
                    "connector_id": request["connector_id"],
                    "decision": payload.decision,
                    "review_note_length": len(payload.review_note),
                }, sort_keys=True),
            ),
        )
        connection.commit()
    except HTTPException:
        if connection.in_transaction:
            connection.rollback()
        raise
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()

    return {
        "request_id": request_id,
        "connector_id": request["connector_id"],
        "status": new_status,
        "message": (
            "Approved. An authorised Fraud Shield platform operator can now provision the "
            "connector and receive its HMAC secret once for secure runtime and bank-side delivery."
            if payload.decision == "approve"
            else "Connector request rejected."
        ),
    }




@router.post("/platform/gateway-connector-requests/{request_id}/provision", status_code=201)
def provision_approved_bank_gateway_connector(
    request_id: str,
    response: Response,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    """Provision an approved connector and disclose its new HMAC secret once to platform ops.

    The HMAC secret is generated in memory, is never written to the application
    database, and is returned only to an authenticated platform administrator.
    The operator must put it in the runtime secret manager and transfer it to
    the bank's adapter through the institution's approved secret channel.
    """
    _require_platform_admin(context)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"

    ensure_gateway_schema(store)
    connection = store.connect()
    try:
        request_row = connection.execute(
            """
            SELECT r.tenant_id, r.connector_id, r.label, r.source_system,
                   r.allowed_event_types_json, r.status, t.status AS tenant_status
            FROM enterprise_gateway_connector_requests r
            JOIN enterprise_tenants t ON t.tenant_id=r.tenant_id
            WHERE r.request_id=?
            """,
            (request_id,),
        ).fetchone()
        if request_row is None:
            raise HTTPException(status_code=404, detail="Connector request not found.")
        if request_row["status"] != "approved_pending_provisioning":
            raise HTTPException(
                status_code=409,
                detail="Only an approved connector request can be provisioned.",
            )
        if request_row["tenant_status"] != "active":
            raise HTTPException(status_code=409, detail="The bank tenant is not active.")
        existing = connection.execute(
            """
            SELECT status FROM enterprise_integration_connectors
            WHERE connector_id=? AND tenant_id=?
            """,
            (request_row["connector_id"], request_row["tenant_id"]),
        ).fetchone()
        if existing is not None:
            raise HTTPException(
                status_code=409,
                detail="This connector has already been provisioned. Its HMAC secret cannot be retrieved again.",
            )
    finally:
        connection.close()

    # Generate only after all review/ownership checks. The value is never stored.
    secret = secrets.token_urlsafe(48)
    try:
        record = register_connector(
            store,
            connector_id=request_row["connector_id"],
            tenant_id=request_row["tenant_id"],
            source_system=request_row["source_system"],
            provisioned_by=context.actor_id,
            allowed_event_types=tuple(json.loads(request_row["allowed_event_types_json"])),
            request_id=request_id,
            secret_fingerprint=gateway_secret_fingerprint(secret),
        )
    except ValueError:
        # A concurrent platform operator may have provisioned it between the
        # preflight query and the registration transaction.
        raise HTTPException(
            status_code=409,
            detail="Connector provisioning could not be completed. Refresh the request and connector inventory.",
        ) from None

    return {
        "request_id": request_id,
        "tenant_id": record["tenant_id"],
        "connector_id": record["connector_id"],
        "label": request_row["label"],
        "source_system": record["source_system"],
        "allowed_event_types": record["allowed_event_types"],
        "status": "active",
        "created_at": record["created_at"],
        "expires_at": record["expires_at"],
        "validity_days": record["validity_days"],
        "secret_environment_variable": secret_environment_name(record["connector_id"]),
        "hmac_secret": secret,
        "shown_once": True,
        "secret_storage": "not_stored_in_application_database",
        "next_steps": [
            "Copy the HMAC secret to the named runtime environment variable in the deployment secret manager, then restart or reload the service.",
            "Transfer the same secret to the bank's authorised adapter operator through an approved secure channel.",
            "Ask the bank to send a synthetic signed sandbox event and verify that the connector's first-event timestamp appears in the Bank Developer Portal.",
            "Never put the secret in source control, email, chat, screenshots, browser storage or ordinary logs.",
        ],
        "message": (
            "Connector provisioned. The HMAC secret is shown once and cannot be retrieved again. "
            "Store it in the runtime secret manager and deliver it to the bank's adapter securely."
        ),
    }


@router.get("/bank/gateway-connectors")
def list_bank_gateway_connectors(
    response: Response,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    """Show only this bank's registered connector metadata and runtime readiness."""
    _require_bank_admin(context)
    response.headers["Cache-Control"] = "no-store"
    ensure_gateway_schema(store)
    items = []
    for connector in list_connectors(store, context.tenant_id):
        active = connector["status"] == "active"
        secret_configured = active and bool(
            connector_secret_candidates(connector["connector_id"], connector)
        )
        safe_connector = {
            key: value for key, value in connector.items()
            if key not in {"active_secret_fingerprint", "next_secret_fingerprint"}
        }
        readiness = (
            "ready_for_signed_sandbox_traffic"
            if active and secret_configured
            else "expired"
            if connector["status"] == "expired"
            else "awaiting_runtime_secret"
            if active
            else "revoked"
        )
        items.append({
            **safe_connector,
            "server_secret_configured": secret_configured,
            "readiness_status": readiness,
            "first_signed_event_received": bool(connector.get("last_seen_at")),
        })
    return {
        "items": items,
        "count": len(items),
        "gateway_path_template": "/api/v1/gateway/{connector_id}/events",
        "note": (
            "Runtime secret readiness is checked on the Fraud Shield server. "
            "A successful bank-side signed event is required to confirm adapter connectivity."
        ),
    }


@router.get("/bank/gateway-connectors/{connector_id}/preflight")
def preflight_bank_gateway_connector(
    connector_id: str,
    response: Response,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    """Check one bank-owned connector without sending or creating a transaction."""
    _require_bank_admin(context)
    response.headers["Cache-Control"] = "no-store"
    ensure_gateway_schema(store)
    connector = next(
        (
            item for item in list_connectors(store, context.tenant_id)
            if item["connector_id"] == connector_id
        ),
        None,
    )
    if connector is None:
        # Deliberately do not disclose whether another bank owns this ID.
        raise HTTPException(status_code=404, detail="Connector not found for this bank.")
    if connector["status"] != "active":
        expired = connector["status"] == "expired"
        return {
            "connector_id": connector_id,
            "ready": False,
            "status": "expired" if expired else "revoked",
            "server_secret_configured": False,
            "first_signed_event_received": bool(connector.get("last_seen_at")),
            "expires_at": connector.get("expires_at"),
            "preflight_only": True,
            "transaction_created": False,
            "message": (
                "This connector lease has expired. Contact Fraud Shield platform operations for a reviewed renewal."
                if expired
                else "This connector is revoked. Request a new connector through the Bank Developer Portal."
            ),
        }

    active_connector = get_active_connector(store, connector_id)
    if active_connector is None or active_connector["tenant_id"] != context.tenant_id:
        return {
            "connector_id": connector_id,
            "ready": False,
            "status": "tenant_or_connector_inactive",
            "server_secret_configured": False,
            "first_signed_event_received": bool(connector.get("last_seen_at")),
            "preflight_only": True,
            "transaction_created": False,
            "message": "The connector or its bank tenant is not active.",
        }

    usable_secret_candidates = connector_secret_candidates(connector_id, active_connector)
    secret_configured = bool(usable_secret_candidates)
    first_event = bool(connector.get("last_seen_at"))
    ready = secret_configured
    return {
        "connector_id": connector_id,
        "ready": ready,
        "status": "ready_for_signed_sandbox_traffic" if ready else "awaiting_runtime_secret",
        "tenant_binding_verified": True,
        "server_secret_configured": secret_configured,
        "first_signed_event_received": first_event,
        "last_seen_at": connector.get("last_seen_at"),
        "expires_at": connector.get("expires_at"),
        "active_secret_version": active_connector.get("active_secret_version"),
        "rotation_pending": bool(active_connector.get("rotation_pending")),
        "rotation_expires_at": active_connector.get("rotation_expires_at"),
        "last_secret_rotated_at": active_connector.get("last_secret_rotated_at"),
        "gateway_endpoint": f"/api/v1/gateway/{connector_id}/events",
        "preflight_only": True,
        "transaction_created": False,
        "message": (
            "Fraud Shield has the connector metadata and its runtime HMAC secret. "
            "Send one synthetic signed sandbox event from the bank adapter to confirm end-to-end connectivity."
            if ready and not first_event
            else "A signed event has already reached this connector. The bank can continue sandbox validation."
            if ready
            else "The connector is registered, but the Fraud Shield runtime secret is not configured yet. Contact platform operations."
        ),
    }


@router.get("/platform/gateway-connectors")
def list_platform_gateway_connectors(
    response: Response,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    """Platform operations inventory for connector expiry and renewal control."""
    _require_platform_admin(context)
    response.headers["Cache-Control"] = "no-store"
    items = list_all_connectors(store)
    for item in items:
        active = item["status"] == "active"
        loaded_secrets = (
            connector_secret_candidates(item["connector_id"], item) if active else ()
        )
        item["server_secret_configured"] = bool(loaded_secrets)
        item["rotation_overlap_active"] = len(loaded_secrets) > 1
        # Fingerprints are runtime verification material, not portal metadata.
        item.pop("active_secret_fingerprint", None)
        item.pop("next_secret_fingerprint", None)
    return {"items": items, "count": len(items)}




@router.post("/platform/gateway-connectors/{connector_id}/rotate", status_code=201)
def prepare_platform_gateway_connector_rotation(
    connector_id: str,
    payload: GatewayConnectorRotationInput,
    response: Response,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    """Issue a one-time candidate and open a bounded, fingerprint-verified overlap."""
    _require_platform_admin(context)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"
    ensure_gateway_schema(store)

    primary_name = secret_environment_name(connector_id)
    current_secret = os.getenv(primary_name, "")
    if len(current_secret.encode("utf-8")) < 32:
        raise HTTPException(
            status_code=409,
            detail="The current primary runtime HMAC secret is not configured. Rotation cannot start.",
        )

    candidate = secrets.token_urlsafe(48)
    try:
        rotation = prepare_gateway_secret_rotation(
            store,
            connector_id=connector_id,
            actor_id=context.actor_id,
            active_secret_fingerprint=gateway_secret_fingerprint(current_secret),
            candidate_secret_fingerprint=gateway_secret_fingerprint(candidate),
            overlap_minutes=payload.overlap_minutes,
            review_note=payload.review_note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None

    return {
        **rotation,
        "status": "rotation_pending",
        "secret_environment_variable": next_secret_environment_name(connector_id),
        "hmac_secret": candidate,
        "shown_once": True,
        "secret_storage": "sha256_fingerprint_only",
        "message": (
            "Replacement HMAC secret issued once. Install it in the _NEXT runtime slot, deliver it to the bank adapter securely, "
            "verify a signed sandbox event, then promote and finalise before the overlap expires."
        ),
        "next_steps": [
            "Add the candidate to the exact _NEXT runtime secret variable shown below; keep the current primary secret unchanged.",
            "Deliver the same candidate to the bank's authorised adapter operator through the approved secure key-exchange channel.",
            "Have the bank switch its sandbox adapter to the candidate and successfully send a signed synthetic event during the overlap window.",
            "Promote the candidate by setting both the primary and _NEXT runtime variables to the candidate, reload the gateway, then finalise the rotation in this portal.",
            "After finalisation succeeds, remove _NEXT from the runtime secret manager and reload the gateway again.",
            "Never put either secret in source control, email, chat, screenshots, browser storage or ordinary logs.",
        ],
    }


@router.post("/platform/gateway-connectors/{connector_id}/rotation/finalize")
def finalize_platform_gateway_connector_rotation(
    connector_id: str,
    payload: GatewayConnectorRotationFinalizeInput,
    response: Response,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    """Finalise only after the new key is present in both runtime slots and bank confirmation is recorded."""
    _require_platform_admin(context)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["Referrer-Policy"] = "no-referrer"
    if payload.bank_adapter_confirmed is not True:
        raise HTTPException(
            status_code=422,
            detail="Confirm that the bank adapter has successfully switched to the candidate and passed a signed sandbox event.",
        )

    primary_secret = os.getenv(secret_environment_name(connector_id), "")
    next_secret = os.getenv(next_secret_environment_name(connector_id), "")
    if len(primary_secret.encode("utf-8")) < 32 or len(next_secret.encode("utf-8")) < 32:
        raise HTTPException(
            status_code=409,
            detail="The promoted candidate must be loaded in both the primary and _NEXT runtime slots before finalisation.",
        )
    if not secrets.compare_digest(primary_secret, next_secret):
        raise HTTPException(
            status_code=409,
            detail="The primary and _NEXT runtime values do not match. Finalisation was not attempted.",
        )

    try:
        result = finalize_gateway_secret_rotation(
            store,
            connector_id=connector_id,
            actor_id=context.actor_id,
            promoted_secret_fingerprint=gateway_secret_fingerprint(primary_secret),
            review_note=payload.review_note,
            bank_adapter_confirmed=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None

    return {
        **result,
        "status": "active",
        "message": (
            "Rotation metadata finalised and audited. The old key is no longer accepted. "
            "Now remove the _NEXT runtime variable and reload the gateway."
        ),
        "runtime_cleanup_required": True,
        "secret_environment_variables_to_keep": [secret_environment_name(connector_id)],
        "secret_environment_variables_to_remove": [next_secret_environment_name(connector_id)],
    }


@router.post("/platform/gateway-connectors/{connector_id}/revoke")
def revoke_platform_gateway_connector(
    connector_id: str,
    payload: GatewayConnectorRevocationInput,
    response: Response,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    """Revoke a connector after key loss, exposure or integration retirement."""
    _require_platform_admin(context)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    ensure_gateway_schema(store)

    connector = next(
        (
            item for item in list_all_connectors(store)
            if item["connector_id"] == connector_id
        ),
        None,
    )
    if connector is None:
        raise HTTPException(status_code=404, detail="Connector not found.")
    if connector["registered_status"] != "active":
        raise HTTPException(status_code=409, detail="Connector is already revoked.")

    revoked = revoke_connector(
        store,
        tenant_id=connector["tenant_id"],
        connector_id=connector_id,
        actor_id=context.actor_id,
        audit_details={
            "review_note": payload.review_note,
            "secret_environment_variable": secret_environment_name(connector_id),
            "secret_slots_to_remove": [
                secret_environment_name(connector_id),
                next_secret_environment_name(connector_id),
            ],
        },
    )
    if not revoked:
        raise HTTPException(status_code=409, detail="Connector could not be revoked.")

    return {
        "connector_id": connector_id,
        "tenant_id": connector["tenant_id"],
        "status": "revoked",
        "secret_environment_variable": secret_environment_name(connector_id),
        "message": (
            "Connector revoked immediately. Remove both the primary and _NEXT HMAC secret variables "
            "from the Fraud Shield runtime secret manager and follow the institution's credential incident process. "
            "Revocation does not erase a secret already copied to the bank's secret store."
        ),
    }


@router.post("/platform/gateway-connectors/{connector_id}/renew")
def renew_platform_gateway_connector(
    connector_id: str,
    payload: GatewayConnectorRenewalInput,
    response: Response,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    """Renew an active or expired connector lease after platform review."""
    _require_platform_admin(context)
    response.headers["Cache-Control"] = "no-store"
    try:
        result = renew_gateway_connector(
            store,
            connector_id=connector_id,
            actor_id=context.actor_id,
            validity_days=payload.validity_days,
            review_note=payload.review_note,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    if result is None:
        raise HTTPException(
            status_code=409,
            detail="Connector is missing, revoked, or its bank tenant is inactive. It cannot be renewed.",
        )
    return {
        **result,
        "message": "Connector lease renewed. HMAC secret values were not changed or returned; follow the separate secret-rotation procedure when rotation is due.",
    }
