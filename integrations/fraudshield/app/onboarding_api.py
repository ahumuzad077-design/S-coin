from __future__ import annotations

import json
import hashlib
import hmac
import os
import re
import secrets
import threading
from datetime import datetime, timedelta, timezone
from pathlib import PurePath
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Depends, File, Form, HTTPException, Request, Response, UploadFile
from pydantic import BaseModel, ConfigDict, Field, StrictInt, field_validator
from fastapi.responses import StreamingResponse

from app.core.tenancy import Permission, Role, TenantContext
from app.tenant_api import _require, get_authenticated_tenant, get_store
from app.core.tenant_store import TenantDataStore
from app.security.turnstile import TurnstileRejected, TurnstileUnavailable, verify_turnstile

router = APIRouter(prefix="/api/v1", tags=["bank onboarding"])
_schema_lock = threading.Lock()
_initialized_databases: set[str] = set()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def ensure_onboarding_schema(store: TenantDataStore) -> None:
    """Create onboarding tables and make this safe for isolated test databases."""
    if store.is_postgres:
        # PostgreSQL schema is exclusively owned by the versioned migration runner.
        return
    database_path = store.database_path
    if database_path in _initialized_databases:
        return
    with _schema_lock:
        if database_path in _initialized_databases:
            return
        connection = store.connect()
        try:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS enterprise_bank_profiles (
                    tenant_id TEXT PRIMARY KEY
                        REFERENCES enterprise_tenants(tenant_id),
                    legal_name TEXT NOT NULL,
                    country_code TEXT NOT NULL,
                    licence_reference TEXT NOT NULL,
                    core_banking_platform TEXT NOT NULL,
                    onboarding_status TEXT NOT NULL DEFAULT 'submitted'
                        CHECK(onboarding_status IN (
                            'submitted', 'in_review', 'sandbox', 'approved', 'rejected'
                        )),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    reviewed_by TEXT,
                    reviewed_at TEXT,
                    review_note TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_bank_profiles_status
                    ON enterprise_bank_profiles(onboarding_status, created_at DESC);

                CREATE TABLE IF NOT EXISTS enterprise_bank_public_submission_events (
                    event_id TEXT PRIMARY KEY, ip_digest TEXT NOT NULL, occurred_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_bank_public_submission_digest_time
                    ON enterprise_bank_public_submission_events(ip_digest, occurred_at DESC);
                CREATE INDEX IF NOT EXISTS idx_bank_public_submission_time
                    ON enterprise_bank_public_submission_events(occurred_at);
                CREATE TABLE IF NOT EXISTS enterprise_bank_documents (
                    document_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    kind TEXT NOT NULL CHECK(kind IN ('documentation','redacted_sample')),
                    filename TEXT NOT NULL, content_type TEXT NOT NULL, sha256 TEXT NOT NULL,
                    byte_size INTEGER NOT NULL, content BLOB NOT NULL, uploaded_by TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_bank_documents_tenant_time
                    ON enterprise_bank_documents(tenant_id, created_at DESC);

                CREATE TABLE IF NOT EXISTS enterprise_bank_integrations (
                    tenant_id TEXT PRIMARY KEY
                        REFERENCES enterprise_tenants(tenant_id),
                    connection_type TEXT NOT NULL
                        CHECK(connection_type IN (
                            'rest_api', 'soap', 'message_queue',
                            'secure_file', 'private_link'
                        )),
                    core_banking_platform TEXT NOT NULL,
                    integration_id TEXT,
                    core_banking_version TEXT NOT NULL DEFAULT '',
                    iso8583_version TEXT NOT NULL DEFAULT '',
                    iso8583_profile TEXT NOT NULL DEFAULT '',
                    source_environment TEXT NOT NULL DEFAULT 'sandbox'
                        CHECK(source_environment IN ('sandbox', 'production')),
                    status TEXT NOT NULL DEFAULT 'configured_unverified'
                        CHECK(status IN ('configured_unverified', 'validation_passed', 'disabled')),
                    configured_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            profile_columns = {row[1] for row in connection.execute("PRAGMA table_info(enterprise_bank_profiles)")}
            for name, declaration in (("core_banking_version", "TEXT NOT NULL DEFAULT ''"), ("connection_type", "TEXT"), ("iso8583_version", "TEXT NOT NULL DEFAULT ''"), ("iso8583_profile", "TEXT NOT NULL DEFAULT ''")):
                if name not in profile_columns:
                    connection.execute(f"ALTER TABLE enterprise_bank_profiles ADD COLUMN {name} {declaration}")
            integration_columns = {row[1] for row in connection.execute("PRAGMA table_info(enterprise_bank_integrations)")}
            for name, declaration in (("integration_id", "TEXT"), ("core_banking_version", "TEXT NOT NULL DEFAULT ''"), ("iso8583_version", "TEXT NOT NULL DEFAULT ''"), ("iso8583_profile", "TEXT NOT NULL DEFAULT ''")):
                if name not in integration_columns:
                    connection.execute(f"ALTER TABLE enterprise_bank_integrations ADD COLUMN {name} {declaration}")
            connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_bank_integrations_integration_id "
                "ON enterprise_bank_integrations(integration_id) WHERE integration_id IS NOT NULL"
            )
            connection.commit()
        finally:
            connection.close()
        _initialized_databases.add(database_path)


def _audit(
    store: TenantDataStore,
    *,
    tenant_id: str,
    actor_id: str,
    action: str,
    entity_ref: str,
    details: dict[str, Any] | None = None,
) -> None:
    connection = store.connect()
    try:
        connection.execute(
            """
            INSERT INTO enterprise_tenant_audit(
                tenant_id, actor_id, action, entity_ref, occurred_at, details_json
            ) VALUES(?, ?, ?, ?, ?, ?)
            """,
            (
                tenant_id, actor_id, action, entity_ref, _now(),
                json.dumps(details or {}, sort_keys=True),
            ),
        )
        connection.commit()
    finally:
        connection.close()


def _profile(store: TenantDataStore, tenant_id: str) -> dict[str, Any] | None:
    connection = store.connect()
    try:
        row = connection.execute(
            """
            SELECT p.tenant_id, t.display_name, p.legal_name, p.country_code,
                   p.licence_reference, p.core_banking_platform,
                   p.onboarding_status, p.created_at, p.updated_at,
                   p.reviewed_by, p.reviewed_at, p.review_note
            FROM enterprise_bank_profiles p
            JOIN enterprise_tenants t ON t.tenant_id=p.tenant_id
            WHERE p.tenant_id=?
            """,
            (tenant_id,),
        ).fetchone()
        return dict(row) if row else None
    finally:
        connection.close()


def is_onboarded_bank(store: TenantDataStore, tenant_id: str) -> bool:
    """True for bank tenants admitted to sandbox or approved evaluation."""
    ensure_onboarding_schema(store)
    connection = store.connect()
    try:
        row = connection.execute(
            """
            SELECT 1 FROM enterprise_bank_profiles
            WHERE tenant_id=? AND onboarding_status IN ('sandbox', 'approved')
            """,
            (tenant_id,),
        ).fetchone()
        return row is not None
    finally:
        connection.close()


class BankApplicationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    display_name: str = Field(min_length=3, max_length=120)
    legal_name: str = Field(min_length=3, max_length=180)
    country_code: str = Field(default="UGA", pattern=r"^[A-Z]{3}$")
    licence_reference: str = Field(min_length=3, max_length=100)
    core_banking_platform: str = Field(min_length=2, max_length=120)
    core_banking_version: str = Field(default="", max_length=120)
    connection_type: str = Field(default="rest_api", pattern=r"^(rest_api|soap|message_queue|secure_file|private_link)$")
    iso8583_version: str = Field(default="", max_length=80)
    iso8583_profile: str = Field(default="", max_length=120)
    turnstile_token: str | None = Field(default=None, max_length=2048, exclude=True)

    @field_validator("licence_reference")
    @classmethod
    def validate_licence_reference(cls, value: str) -> str:
        if not re.fullmatch(r"[A-Za-z0-9._/-]{3,100}", value):
            raise ValueError("licence_reference contains unsupported characters")
        return value


class BankStatusInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    status: str = Field(pattern=r"^(in_review|sandbox|approved|rejected)$")
    review_note: str = Field(default="", max_length=1000)


class CredentialIssueInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    actor_id: str = Field(min_length=3, max_length=100)
    role: str = Field(pattern=r"^(tenant_admin|analyst|auditor|evaluator)$")
    label: str = Field(min_length=3, max_length=120)
    expires_at: str | None = Field(default=None, max_length=40)


class BankIntegrationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    connection_type: str = Field(
        pattern=r"^(rest_api|soap|message_queue|secure_file|private_link)$"
    )
    core_banking_platform: str = Field(min_length=2, max_length=120)
    source_environment: str = Field(default="sandbox", pattern=r"^(sandbox|production)$")
    core_banking_version: str = Field(default="", max_length=120)
    iso8583_version: str = Field(default="", max_length=80)
    iso8583_profile: str = Field(default="", max_length=120)


def _public_applications_enabled() -> bool:
    flag = os.getenv("FRAUDSHIELD_PUBLIC_APPLICATIONS_ENABLED", "true").lower() in {"1", "true", "yes"}
    return flag and bool(os.getenv("TURNSTILE_SITE_KEY")) and bool(os.getenv("TURNSTILE_SECRET_KEY"))


@router.get("/bank/portal-config")
def bank_portal_config():
    return {"applications_enabled": _public_applications_enabled(), "turnstile_site_key": os.getenv("TURNSTILE_SITE_KEY", "")}


def _record_public_submission(store: TenantDataStore, ip: str) -> None:
    key = os.getenv("FRAUDSHIELD_RATE_LIMIT_HMAC_KEY", "")
    if len(key.encode()) < 32:
        raise HTTPException(status_code=503, detail="Public application service unavailable")
    digest = hmac.new(key.encode(), ip.encode(), hashlib.sha256).hexdigest()
    now = datetime.now(timezone.utc)
    cutoff = (now - timedelta(hours=1)).isoformat()
    connection = store.connect()
    try:
        connection.execute("BEGIN" if store.is_postgres else "BEGIN IMMEDIATE")
        if store.is_postgres:
            # Transaction-scoped lock serializes requests sharing the keyed IP digest.
            lock_id = int.from_bytes(bytes.fromhex(digest[:16]), "big", signed=True)
            connection.execute("SELECT pg_advisory_xact_lock(?)", (lock_id,))
        connection.execute(
            "DELETE FROM enterprise_bank_public_submission_events WHERE occurred_at<?",
            (cutoff,),
        )
        row = connection.execute("SELECT occurred_at FROM enterprise_bank_public_submission_events WHERE ip_digest=? AND occurred_at>? ORDER BY occurred_at LIMIT 1", (digest, cutoff)).fetchone()
        count = connection.execute("SELECT COUNT(*) FROM enterprise_bank_public_submission_events WHERE ip_digest=? AND occurred_at>?", (digest, cutoff)).fetchone()[0]
        if count >= 5:
            expiry = datetime.fromisoformat(row[0]) + timedelta(hours=1)
            retry = max(1, int((expiry - now).total_seconds()))
            connection.rollback()
            raise HTTPException(status_code=429, detail="Submission limit reached", headers={"Retry-After": str(retry)})
        connection.execute("INSERT INTO enterprise_bank_public_submission_events(event_id,ip_digest,occurred_at) VALUES(?,?,?)", (str(uuid4()), digest, now.isoformat()))
        connection.commit()
    except HTTPException:
        raise
    except Exception:
        connection.rollback()
        raise HTTPException(status_code=503, detail="Public application service unavailable") from None
    finally:
        connection.close()


class BankAdapterCredentialInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)
    label: str = Field(min_length=3, max_length=120)
    source_system: str = Field(
        min_length=2,
        max_length=80,
        pattern=r"^[a-z][a-z0-9._:-]{1,79}$",
    )
    validity_days: StrictInt = Field(default=90, ge=1, le=365)


def _create_bank_application(
    store: TenantDataStore,
    payload: BankApplicationInput,
    *,
    actor_id: str,
) -> str:
    """Create an isolated bank tenant in submitted state without issuing access."""
    ensure_onboarding_schema(store)
    slug = re.sub(r"[^a-z0-9]+", "-", payload.display_name.casefold()).strip("-")[:32]
    tenant_id = f"bank-{slug or 'institution'}-{secrets.token_hex(4)}"
    try:
        store.create_tenant(tenant_id, payload.display_name)
    except ValueError:
        raise HTTPException(status_code=409, detail="Could not create a unique bank tenant") from None

    connection = store.connect()
    try:
        connection.execute(
            """
            INSERT INTO enterprise_bank_profiles(
                tenant_id, legal_name, country_code, licence_reference,
                core_banking_platform, core_banking_version, connection_type,
                iso8583_version, iso8583_profile, onboarding_status, created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, 'submitted', ?, ?)
            """,
            (
                tenant_id, payload.legal_name, payload.country_code,
                payload.licence_reference, payload.core_banking_platform, payload.core_banking_version,
                payload.connection_type, payload.iso8583_version, payload.iso8583_profile, _now(), _now(),
            ),
        )
        connection.commit()
    finally:
        connection.close()

    _audit(
        store, tenant_id=tenant_id, actor_id=actor_id,
        action="BANK_ONBOARDING_SUBMITTED", entity_ref=tenant_id,
        details={
            "country_code": payload.country_code,
            "core_banking_platform": payload.core_banking_platform,
            "channel": "public_bank_portal" if actor_id == "bank-portal-applicant" else "platform_operations",
        },
    )
    return tenant_id


def _platform_admin(context: TenantContext) -> None:
    _require(context, Permission.TENANT_MANAGE)
    if Role.PLATFORM_ADMIN not in context.roles:
        raise HTTPException(status_code=403, detail="Platform administrator permission required")


def _bank_status(store: TenantDataStore, tenant_id: str) -> str:
    profile = _profile(store, tenant_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Bank tenant not found")
    return str(profile["onboarding_status"])


@router.post("/platform/banks", status_code=201)
def create_bank_application(
    payload: BankApplicationInput,
    response: Response,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _platform_admin(context)
    tenant_id = _create_bank_application(store, payload, actor_id=context.actor_id)
    response.headers["Cache-Control"] = "no-store"
    return {
        "tenant_id": tenant_id,
        "onboarding_status": "submitted",
        "message": "Bank application created. Review and sandbox access must be approved by Fraud Shield operations.",
    }


@router.post("/bank/applications", status_code=201)
async def submit_public_bank_application(
    payload: BankApplicationInput,
    request: Request,
    response: Response,
    store: TenantDataStore = Depends(get_store),
):
    """Accept a bank's portal application; review is required before any key exists."""
    if not _public_applications_enabled():
        raise HTTPException(status_code=503, detail="Public applications are unavailable")
    if not payload.turnstile_token:
        raise HTTPException(status_code=503, detail="Turnstile verification unavailable")
    remote_ip = request.client.host if request.client else None
    if not remote_ip:
        raise HTTPException(status_code=503, detail="Client address unavailable")
    try:
        await verify_turnstile(
            secret=os.getenv("TURNSTILE_SECRET_KEY"), token=payload.turnstile_token,
            remoteip=remote_ip,
            expected_hostname=os.getenv("TURNSTILE_EXPECTED_HOSTNAME") or None,
            expected_action=os.getenv("TURNSTILE_EXPECTED_ACTION") or None,
        )
    except TurnstileRejected:
        raise HTTPException(status_code=403, detail="Turnstile verification failed") from None
    except TurnstileUnavailable:
        raise HTTPException(status_code=503, detail="Turnstile verification unavailable") from None
    ensure_onboarding_schema(store)
    _record_public_submission(store, remote_ip)
    tenant_id = _create_bank_application(store, payload, actor_id="bank-portal-applicant")
    response.headers["Cache-Control"] = "no-store"
    return {
        "application_id": tenant_id,
        "onboarding_status": "submitted",
        "message": (
            "Application submitted. Fraud Shield operations must review it and admit the bank to sandbox "
            "before a one-time administrator key can be issued."
        ),
        "credentials_issued": False,
    }


@router.get("/platform/banks")
def list_bank_applications(
    status: str | None = None,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _platform_admin(context)
    ensure_onboarding_schema(store)
    connection = store.connect()
    try:
        if status:
            rows = connection.execute(
                """
                SELECT p.tenant_id, t.display_name, p.legal_name, p.country_code,
                       p.licence_reference, p.core_banking_platform,
                       p.onboarding_status, p.created_at, p.updated_at
                FROM enterprise_bank_profiles p
                JOIN enterprise_tenants t ON t.tenant_id=p.tenant_id
                WHERE p.onboarding_status=?
                ORDER BY p.created_at DESC LIMIT 500
                """,
                (status,),
            ).fetchall()
        else:
            rows = connection.execute(
                """
                SELECT p.tenant_id, t.display_name, p.legal_name, p.country_code,
                       p.licence_reference, p.core_banking_platform,
                       p.onboarding_status, p.created_at, p.updated_at
                FROM enterprise_bank_profiles p
                JOIN enterprise_tenants t ON t.tenant_id=p.tenant_id
                ORDER BY p.created_at DESC LIMIT 500
                """
            ).fetchall()
        return {"items": [dict(row) for row in rows], "count": len(rows)}
    finally:
        connection.close()


@router.get("/platform/banks/{tenant_id}")
def get_bank_application(
    tenant_id: str,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _platform_admin(context)
    ensure_onboarding_schema(store)
    profile = _profile(store, tenant_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Bank tenant not found")
    return profile


@router.patch("/platform/banks/{tenant_id}/status")
def update_bank_status(
    tenant_id: str,
    payload: BankStatusInput,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _platform_admin(context)
    ensure_onboarding_schema(store)
    current = _bank_status(store, tenant_id)
    allowed = {
        "submitted": {"in_review", "rejected"},
        "in_review": {"sandbox", "rejected"},
        "sandbox": {"approved", "rejected"},
        "approved": set(),
        "rejected": set(),
    }
    if payload.status not in allowed[current]:
        raise HTTPException(
            status_code=409,
            detail={"code": "INVALID_ONBOARDING_TRANSITION", "from": current, "to": payload.status},
        )
    connection = store.connect()
    integration_id = None
    try:
        connection.execute(
            """
            UPDATE enterprise_bank_profiles
            SET onboarding_status=?, updated_at=?, reviewed_by=?, reviewed_at=?, review_note=?
            WHERE tenant_id=?
            """,
            (payload.status, _now(), context.actor_id, _now(), payload.review_note.strip(), tenant_id),
        )
        if payload.status == "sandbox":
            existing = connection.execute(
                "SELECT integration_id FROM enterprise_bank_integrations WHERE tenant_id=?",
                (tenant_id,),
            ).fetchone()
            integration_id = existing["integration_id"] if existing else str(uuid4())
            if existing is None:
                profile = connection.execute(
                    "SELECT core_banking_platform, core_banking_version, connection_type, iso8583_version, iso8583_profile "
                    "FROM enterprise_bank_profiles WHERE tenant_id=?",
                    (tenant_id,),
                ).fetchone()
                if profile is None or not profile["connection_type"]:
                    connection.rollback()
                    raise HTTPException(
                        status_code=409,
                        detail="Complete the bank's integration method before sandbox admission.",
                    )
                connection.execute(
                    """
                    INSERT INTO enterprise_bank_integrations(
                        tenant_id, integration_id, connection_type, core_banking_platform,
                        core_banking_version, iso8583_version, iso8583_profile,
                        source_environment, status, configured_by, created_at, updated_at
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, 'sandbox', 'configured_unverified', ?, ?, ?)
                    """,
                    (
                        tenant_id, integration_id, profile["connection_type"],
                        profile["core_banking_platform"], profile["core_banking_version"],
                        profile["iso8583_version"], profile["iso8583_profile"],
                        context.actor_id, _now(), _now(),
                    ),
                )
        connection.commit()
    finally:
        connection.close()
    _audit(
        store, tenant_id=tenant_id, actor_id=context.actor_id,
        action="BANK_ONBOARDING_STATUS_CHANGED", entity_ref=tenant_id,
        details={"from": current, "to": payload.status, "review_note_length": len(payload.review_note), "integration_id": integration_id},
    )
    return {"tenant_id": tenant_id, "previous_status": current, "onboarding_status": payload.status, "integration_id": integration_id}


@router.post("/platform/banks/{tenant_id}/credentials", status_code=201)
def issue_initial_bank_credential(
    tenant_id: str,
    payload: CredentialIssueInput,
    response: Response,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _platform_admin(context)
    ensure_onboarding_schema(store)
    status = _bank_status(store, tenant_id)
    if status not in {"sandbox", "approved"}:
        raise HTTPException(status_code=409, detail="Bank must pass review and enter sandbox before credentials can be issued.")
    if status == "approved":
        raise HTTPException(
            status_code=409,
            detail="Production credentials are available only through the production credential endpoint in a production environment.",
        )
    try:
        api_key = store.issue_credential(
            tenant_id=tenant_id,
            actor_id=payload.actor_id,
            role=Role(payload.role),
            label=payload.label,
            expires_at=payload.expires_at,
            environment=store.environment,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    credential_id = store.credential_id_for_api_key(api_key)
    response.headers["Cache-Control"] = "no-store"
    return {
        "credential_id": credential_id,
        "tenant_id": tenant_id,
        "role": payload.role,
        "environment": store.environment,
        "api_key": api_key,
        "shown_once": True,
        "message": "Store this key in the bank's approved secrets manager. It cannot be retrieved again.",
    }


@router.post("/platform/banks/{tenant_id}/production-credentials", status_code=201)
def issue_production_bank_credential(
    tenant_id: str,
    response: Response,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _platform_admin(context)
    ensure_onboarding_schema(store)
    if _bank_status(store, tenant_id) != "approved":
        raise HTTPException(status_code=409, detail="Bank must be approved before production credentials can be issued.")
    if store.environment != "production":
        raise HTTPException(status_code=409, detail="Production credentials can be issued only in the production environment.")
    try:
        api_key = store.issue_credential(
            tenant_id=tenant_id, actor_id=context.actor_id,
            role=Role.TENANT_ADMIN, label="Bank production administrator",
            environment="production",
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    return {"tenant_id": tenant_id, "environment": "production", "api_key": api_key,
            "shown_once": True, "message": "Store this key securely; it cannot be retrieved again."}
@router.get("/bank/me")
def bank_tenant_profile(
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.TENANT_READ)
    ensure_onboarding_schema(store)
    profile = _profile(store, context.tenant_id)
    if profile is None:
        raise HTTPException(status_code=404, detail="Bank tenant profile not found")
    return {
        **profile,
        "api_mode": "sandbox_evaluation",
        "ingestion_endpoint": "/api/v1/events",
        "network_analysis": "deferred_background",
        "production_ready": False,
        "can_manage_credentials": (
            Role.TENANT_ADMIN in context.roles
            and profile["onboarding_status"] == "sandbox"
        ),
    }


_DOCUMENT_TYPES = {".pdf": "application/pdf", ".txt": "text/plain", ".json": "application/json", ".xml": "application/xml"}
_MAX_DOCUMENT_BYTES = 5 * 1024 * 1024

def _document_headers(response: Response) -> None:
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"

@router.post("/bank/integration/documents", status_code=201)
async def upload_bank_documents(
    response: Response,
    kind: str = Form(...),
    files: list[UploadFile] = File(...),
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.USER_MANAGE)
    if Role.TENANT_ADMIN not in context.roles:
        raise HTTPException(status_code=403, detail="Bank tenant administrator permission required")
    if _bank_status(store, context.tenant_id) not in {"sandbox", "approved"}:
        raise HTTPException(status_code=409, detail="Document uploads require sandbox admission")
    if kind not in {"documentation", "redacted_sample"}:
        raise HTTPException(status_code=422, detail="Unsupported document kind")
    if not 1 <= len(files) <= 5:
        raise HTTPException(status_code=422, detail="Upload between one and five files")
    saved = []
    for upload in files:
        filename = upload.filename or ""
        if (filename != PurePath(filename).name or "/" in filename or "\\" in filename
                or not filename or len(filename) > 255 or any(ord(ch) < 32 or ord(ch) == 127 for ch in filename)
                or filename in {".", ".."}):
            raise HTTPException(status_code=422, detail="Invalid file name")
        ext = PurePath(filename).suffix.lower()
        expected = _DOCUMENT_TYPES.get(ext)
        mime = (upload.content_type or "").split(";", 1)[0].strip().lower()
        accepted_mimes = {expected}
        if ext == ".json": accepted_mimes.add("text/json")
        if ext == ".xml": accepted_mimes.add("text/xml")
        if not expected or mime not in accepted_mimes:
            raise HTTPException(status_code=422, detail="File extension and MIME type must match an allowed document format")
        content = await upload.read(_MAX_DOCUMENT_BYTES + 1)
        if len(content) > _MAX_DOCUMENT_BYTES:
            raise HTTPException(status_code=413, detail="Each file must be no larger than 5 MiB")
        if ext in {".txt", ".json", ".xml"}:
            try: content.decode("utf-8", errors="strict")
            except UnicodeDecodeError: raise HTTPException(status_code=422, detail="Text documents must be valid UTF-8") from None
        document_id = str(uuid4()); digest = hashlib.sha256(content).hexdigest()
        conn = store.connect()
        try:
            conn.execute("INSERT INTO enterprise_bank_documents(document_id,tenant_id,kind,filename,content_type,sha256,byte_size,content,uploaded_by,created_at) VALUES(?,?,?,?,?,?,?,?,?,?)",
                         (document_id, context.tenant_id, kind, filename, expected, digest, len(content), content, context.actor_id, _now()))
            conn.commit()
        finally: conn.close()
        saved.append({"document_id": document_id, "filename": filename, "kind": kind, "content_type": expected, "sha256": digest, "byte_size": len(content)})
    _document_headers(response)
    return {"message": "Documents uploaded.", "items": saved, "count": len(saved)}

@router.get("/bank/integration/documents")
def list_bank_documents(
    response: Response, tenant_id: str | None = None,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.USER_MANAGE)
    platform = Role.PLATFORM_ADMIN in context.roles
    if platform:
        if not tenant_id: raise HTTPException(status_code=422, detail="Platform administrators must target a tenant")
        target = tenant_id
    else:
        if Role.TENANT_ADMIN not in context.roles: raise HTTPException(status_code=403, detail="Bank tenant administrator permission required")
        target = context.tenant_id
        if tenant_id and tenant_id != target: raise HTTPException(status_code=404, detail="Documents not found")
    conn = store.connect()
    try:
        rows = conn.execute("SELECT document_id,tenant_id,kind,filename,content_type,sha256,byte_size,uploaded_by,created_at FROM enterprise_bank_documents WHERE tenant_id=? ORDER BY created_at DESC LIMIT 100", (target,)).fetchall()
        result = [dict(r) for r in rows]
    finally: conn.close()
    _document_headers(response)
    return {"items": result, "count": len(result)}

@router.get("/bank/integration/documents/{document_id}")
def download_bank_document(
    document_id: str, response: Response, tenant_id: str | None = None,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.USER_MANAGE)
    platform = Role.PLATFORM_ADMIN in context.roles
    if platform:
        if not tenant_id: raise HTTPException(status_code=422, detail="Platform administrators must target a tenant")
        target = tenant_id
    else:
        if Role.TENANT_ADMIN not in context.roles: raise HTTPException(status_code=403, detail="Bank tenant administrator permission required")
        target = context.tenant_id
        if tenant_id and tenant_id != target: raise HTTPException(status_code=404, detail="Document not found")
    conn = store.connect()
    try:
        row = conn.execute("SELECT filename,content_type,content FROM enterprise_bank_documents WHERE document_id=? AND tenant_id=?", (document_id,target)).fetchone()
    finally: conn.close()
    if row is None: raise HTTPException(status_code=404, detail="Document not found")
    filename = re.sub(r"[^A-Za-z0-9._-]", "_", row["filename"])[:255] or "document"
    response.headers["Cache-Control"] = "no-store"; response.headers["Pragma"] = "no-cache"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return StreamingResponse(iter([bytes(row["content"])]), media_type=row["content_type"], headers={"Content-Disposition": f'attachment; filename="{filename}"', "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})

@router.get("/bank/integration")
def get_bank_integration(
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.TENANT_READ)
    ensure_onboarding_schema(store)
    connection = store.connect()
    try:
        row = connection.execute(
            """
            SELECT integration_id, connection_type, core_banking_platform, core_banking_version,
                   iso8583_version, iso8583_profile, source_environment,
                   status, configured_by, created_at, updated_at
            FROM enterprise_bank_integrations WHERE tenant_id=?
            """,
            (context.tenant_id,),
        ).fetchone()
        if row is None:
            return {"configured": False, "allowed_connection_types": [
                "rest_api", "soap", "message_queue", "secure_file", "private_link"
            ]}
        return {"configured": True, **dict(row)}
    finally:
        connection.close()


@router.put("/bank/integration")
def save_bank_integration(
    payload: BankIntegrationInput,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.CONFIG_MANAGE)
    ensure_onboarding_schema(store)
    status = _bank_status(store, context.tenant_id)
    if status not in {"sandbox", "approved"}:
        raise HTTPException(status_code=409, detail="Integration configuration is available after sandbox approval.")
    if payload.source_environment != "sandbox":
        raise HTTPException(
            status_code=409,
            detail="Only sandbox configuration is enabled. Production connectivity requires a separate bank security assessment.",
        )
    connection = store.connect()
    try:
        connection.execute(
            """
            INSERT INTO enterprise_bank_integrations(
                tenant_id, integration_id, connection_type, core_banking_platform,
                core_banking_version, iso8583_version, iso8583_profile,
                source_environment, status, configured_by, created_at, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, 'sandbox', 'configured_unverified', ?, ?, ?)
            ON CONFLICT(tenant_id) DO UPDATE SET
                integration_id=COALESCE(enterprise_bank_integrations.integration_id, excluded.integration_id),
                connection_type=excluded.connection_type,
                core_banking_platform=excluded.core_banking_platform,
                core_banking_version=excluded.core_banking_version,
                iso8583_version=excluded.iso8583_version,
                iso8583_profile=excluded.iso8583_profile,
                source_environment='sandbox',
                status='configured_unverified',
                configured_by=excluded.configured_by,
                updated_at=excluded.updated_at
            """,
            (
                context.tenant_id, str(uuid4()), payload.connection_type,
                payload.core_banking_platform, payload.core_banking_version,
                payload.iso8583_version, payload.iso8583_profile, context.actor_id, _now(), _now(),
            ),
        )
        connection.commit()
        saved = connection.execute("SELECT integration_id FROM enterprise_bank_integrations WHERE tenant_id=?", (context.tenant_id,)).fetchone()
        stable_integration_id = saved["integration_id"]
    finally:
        connection.close()
    _audit(
        store, tenant_id=context.tenant_id, actor_id=context.actor_id,
        action="BANK_INTEGRATION_CONFIGURED", entity_ref=context.tenant_id,
        details={"connection_type": payload.connection_type, "source_environment": "sandbox"},
    )
    return {
        "configured": True,
        "status": "configured_unverified",
        "connection_type": payload.connection_type,
        "core_banking_platform": payload.core_banking_platform,
        "integration_id": stable_integration_id,
        "core_banking_version": payload.core_banking_version,
        "iso8583_version": payload.iso8583_version,
        "iso8583_profile": payload.iso8583_profile,
        "ingestion_endpoint": "/api/v1/events",
        "message": "Configuration saved. No live connection has been tested or established.",
    }


@router.get("/bank/credentials")
def list_bank_credentials(
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.USER_MANAGE)
    ensure_onboarding_schema(store)
    connection = store.connect()
    try:
        rows = connection.execute(
            """
            SELECT credential_id, actor_id, role, label, status,
                   created_at, expires_at, revoked_at, last_used_at,
                   permission_overrides_json, source_system, allowed_event_types_json
            FROM enterprise_api_credentials
            WHERE tenant_id=? ORDER BY created_at DESC LIMIT 100
            """,
            (context.tenant_id,),
        ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            permissions = json.loads(item.pop("permission_overrides_json") or "[]")
            allowed_event_types = json.loads(item.pop("allowed_event_types_json") or "[]")
            item["permissions"] = permissions
            item["allowed_event_types"] = allowed_event_types
            item["credential_type"] = (
                "bank_adapter"
                if item.get("source_system")
                and set(permissions) == {
                    Permission.EVENT_INGEST.value, Permission.EVENT_ANALYSE.value
                }
                and set(allowed_event_types) == {
                    "banking.transaction", "banking.account_activity"
                }
                else "developer"
            )
            items.append(item)
        return {"items": items, "count": len(items)}
    finally:
        connection.close()


@router.post("/bank/adapter-credentials", status_code=201)
def issue_bank_adapter_credential(
    payload: BankAdapterCredentialInput,
    response: Response,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    """Let a sandbox bank admin issue an ingest-only key for one adapter source."""
    _require(context, Permission.USER_MANAGE)
    if Role.TENANT_ADMIN not in context.roles:
        raise HTTPException(status_code=403, detail="Bank tenant administrator permission required.")
    ensure_onboarding_schema(store)
    status = _bank_status(store, context.tenant_id)
    if status != "sandbox":
        raise HTTPException(
            status_code=409,
            detail="Bank adapter keys are available only after sandbox admission. Production credentials are not enabled.",
        )

    try:
        api_key = store.issue_adapter_credential(
            tenant_id=context.tenant_id,
            actor_id=context.actor_id,
            label=payload.label,
            source_system=payload.source_system,
            validity_days=payload.validity_days,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None

    credential_id = store.credential_id_for_api_key(api_key)
    connection = store.connect()
    try:
        row = connection.execute(
            """
            SELECT expires_at FROM enterprise_api_credentials
            WHERE credential_id=? AND tenant_id=?
            """,
            (credential_id, context.tenant_id),
        ).fetchone()
    finally:
        connection.close()

    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    response.headers["Expires"] = "0"
    response.headers["Referrer-Policy"] = "no-referrer"
    return {
        "credential_id": credential_id,
        "credential_type": "bank_adapter",
        "source_system": payload.source_system,
        "permissions": sorted([
            Permission.EVENT_INGEST.value, Permission.EVENT_ANALYSE.value
        ]),
        "environment": "sandbox",
        "endpoint": "/api/v1/events",
        "api_key": api_key,
        "expires_at": row["expires_at"] if row else None,
        "shown_once": True,
        "message": (
            "Sandbox adapter key generated. It can submit events for this source only. "
            "Copy it into the bank adapter's approved secret store; it cannot be retrieved again."
        ),
    }


@router.post("/bank/credentials", status_code=201)
def issue_bank_developer_credential(
    payload: CredentialIssueInput,
    response: Response,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.USER_MANAGE)
    ensure_onboarding_schema(store)
    status = _bank_status(store, context.tenant_id)
    if status not in {"sandbox", "approved"}:
        raise HTTPException(status_code=409, detail="Bank is not cleared for sandbox integration.")
    if payload.role == Role.TENANT_ADMIN.value:
        raise HTTPException(status_code=403, detail="Tenant administrators cannot create additional administrator credentials.")
    if status == "approved":
        raise HTTPException(
            status_code=409,
            detail="Production credentials are not enabled in this development build.",
        )
    try:
        api_key = store.issue_credential(
            tenant_id=context.tenant_id,
            actor_id=payload.actor_id,
            role=Role(payload.role),
            label=payload.label,
            expires_at=payload.expires_at,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from None
    credential_id = store.credential_id_for_api_key(api_key)
    response.headers["Cache-Control"] = "no-store"
    return {
        "credential_id": credential_id,
        "role": payload.role,
        "environment": "sandbox",
        "api_key": api_key,
        "shown_once": True,
        "message": "Copy this key now and store it in an approved secrets manager. It will not be shown again.",
    }


@router.post("/bank/credentials/{credential_id}/revoke")
def revoke_bank_credential(
    credential_id: str,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require(context, Permission.USER_MANAGE)
    ensure_onboarding_schema(store)
    connection = store.connect()
    try:
        owned = connection.execute(
            """
            SELECT 1 FROM enterprise_api_credentials
            WHERE credential_id=? AND tenant_id=? AND status='active'
            """,
            (credential_id, context.tenant_id),
        ).fetchone()
    finally:
        connection.close()
    if owned is None:
        raise HTTPException(status_code=404, detail="Active credential not found")
    if not store.revoke_credential(credential_id):
        raise HTTPException(status_code=409, detail="Credential could not be revoked")
    return {"ok": True, "credential_id": credential_id, "status": "revoked"}
