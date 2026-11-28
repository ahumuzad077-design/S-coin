from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query

from app.core.network_worker import ensure_network_outbox
from app.core.tenant_store import TenantDataStore
from app.core.tenancy import Permission, Role, TenantContext
from app.tenant_api import _require, get_authenticated_tenant, get_store


router = APIRouter(prefix="/api/v1", tags=["network outbox operations"])

OUTBOX_STATUSES = ("pending", "processing", "completed", "failed")
MAX_MANUAL_RETRIES = 3
_ERROR_CLASS = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,79}$")


def _require_bank_admin(context: TenantContext) -> None:
    if Role.TENANT_ADMIN not in context.roles:
        raise HTTPException(status_code=403, detail="Bank tenant administrator role required")
    _require(context, Permission.CONFIG_MANAGE)


def _require_platform_admin(context: TenantContext) -> None:
    if Role.PLATFORM_ADMIN not in context.roles:
        raise HTTPException(status_code=403, detail="Platform administrator role required")
    _require(context, Permission.CONFIG_MANAGE)


def _parse_timestamp(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def _age_seconds(value: str | None) -> int | None:
    parsed = _parse_timestamp(value)
    if parsed is None:
        return None
    return max(0, int((datetime.now(timezone.utc) - parsed).total_seconds()))


def _job_view(row) -> dict:
    raw_error = row["last_error"]
    error_class = raw_error if isinstance(raw_error, str) and _ERROR_CLASS.fullmatch(raw_error) else (
        "UnknownError" if raw_error else None
    )
    return {
        "event_id": row["event_id"],
        "status": row["status"],
        "attempts": row["attempts"],
        "manual_retry_count": row["manual_retry_count"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "next_attempt_at": row["next_attempt_at"],
        "lease_expires_at": row["lease_expires_at"],
        "last_error_class": error_class,
        "last_requeued_at": row["last_requeued_at"],
        "last_requeued_by": row["last_requeued_by"],
    }


def _tenant_snapshot(
    store: TenantDataStore, tenant_id: str, limit: int
) -> dict:
    ensure_network_outbox(store)
    connection = store.connect()
    try:
        tenant = connection.execute(
            "SELECT 1 FROM enterprise_tenants WHERE tenant_id=?",
            (tenant_id,),
        ).fetchone()
        if tenant is None:
            raise HTTPException(status_code=404, detail="Tenant not found")

        counts = {status: 0 for status in OUTBOX_STATUSES}
        for row in connection.execute(
            """
            SELECT status, COUNT(*) AS item_count
            FROM enterprise_network_outbox
            WHERE tenant_id=?
            GROUP BY status
            """,
            (tenant_id,),
        ).fetchall():
            if row["status"] in counts:
                counts[row["status"]] = int(row["item_count"])

        oldest = connection.execute(
            """
            SELECT created_at FROM enterprise_network_outbox
            WHERE tenant_id=? AND status='pending'
            ORDER BY created_at ASC LIMIT 1
            """,
            (tenant_id,),
        ).fetchone()
        rows = connection.execute(
            """
            SELECT event_id, status, attempts, manual_retry_count,
                   created_at, updated_at, last_error, next_attempt_at,
                   lease_expires_at, last_requeued_at, last_requeued_by
            FROM enterprise_network_outbox
            WHERE tenant_id=?
            ORDER BY
                CASE status
                    WHEN 'failed' THEN 0
                    WHEN 'processing' THEN 1
                    WHEN 'pending' THEN 2
                    ELSE 3
                END,
                created_at ASC
            LIMIT ?
            """,
            (tenant_id, limit),
        ).fetchall()
        return {
            "tenant_id": tenant_id,
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "counts": counts,
            "total_jobs": sum(counts.values()),
            "oldest_pending_age_seconds": _age_seconds(oldest["created_at"]) if oldest else None,
            "items": [_job_view(row) for row in rows],
            "limit": limit,
        }
    finally:
        connection.close()


def _platform_summary(store: TenantDataStore) -> dict:
    ensure_network_outbox(store)
    connection = store.connect()
    try:
        counts = {status: 0 for status in OUTBOX_STATUSES}
        by_tenant: dict[str, dict] = {}
        rows = connection.execute(
            """
            SELECT tenant_id, status, COUNT(*) AS item_count,
                   MIN(CASE WHEN status='pending' THEN created_at END) AS oldest_pending
            FROM enterprise_network_outbox
            GROUP BY tenant_id, status
            ORDER BY tenant_id
            """
        ).fetchall()
        oldest_overall: str | None = None
        for row in rows:
            tenant_id = row["tenant_id"]
            item = by_tenant.setdefault(
                tenant_id,
                {"tenant_id": tenant_id, "counts": {status: 0 for status in OUTBOX_STATUSES}},
            )
            status = row["status"]
            if status in counts:
                amount = int(row["item_count"])
                counts[status] += amount
                item["counts"][status] = amount
            candidate = row["oldest_pending"]
            if candidate and (oldest_overall is None or candidate < oldest_overall):
                oldest_overall = candidate

        for item in by_tenant.values():
            item["total_jobs"] = sum(item["counts"].values())
        return {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "counts": counts,
            "total_jobs": sum(counts.values()),
            "oldest_pending_age_seconds": _age_seconds(oldest_overall),
            "tenants": list(by_tenant.values())[:200],
            "tenant_count": len(by_tenant),
        }
    finally:
        connection.close()


def _requeue_failed_job(
    store: TenantDataStore,
    *,
    tenant_id: str,
    event_id: str,
    actor_id: str,
) -> dict:
    ensure_network_outbox(store)
    now = datetime.now(timezone.utc).isoformat()
    connection = store.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """
            SELECT status, attempts, manual_retry_count
            FROM enterprise_network_outbox
            WHERE tenant_id=? AND event_id=?
            """,
            (tenant_id, event_id),
        ).fetchone()
        if row is None:
            connection.rollback()
            raise HTTPException(status_code=404, detail="Outbox job not found")
        if row["status"] != "failed":
            connection.rollback()
            raise HTTPException(
                status_code=409,
                detail={"code": "OUTBOX_JOB_NOT_FAILED", "message": "Only failed jobs can be manually requeued."},
            )
        if int(row["manual_retry_count"]) >= MAX_MANUAL_RETRIES:
            connection.rollback()
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "OUTBOX_MANUAL_RETRY_LIMIT",
                    "message": "This job has reached the manual retry limit. Escalate it for operator investigation.",
                },
            )

        retry_count = int(row["manual_retry_count"]) + 1
        previous_attempts = int(row["attempts"])
        connection.execute(
            """
            UPDATE enterprise_network_outbox
            SET status='pending', attempts=0, updated_at=?, last_error=NULL,
                next_attempt_at=NULL, lease_token=NULL, lease_expires_at=NULL,
                manual_retry_count=?, last_requeued_at=?, last_requeued_by=?
            WHERE tenant_id=? AND event_id=? AND status='failed'
            """,
            (now, retry_count, now, actor_id, tenant_id, event_id),
        )
        connection.execute(
            """
            INSERT INTO enterprise_tenant_audit(
                tenant_id, actor_id, action, entity_ref, occurred_at, details_json
            ) VALUES(?, ?, 'NETWORK_OUTBOX_MANUAL_REQUEUE', ?, ?, ?)
            """,
            (
                tenant_id, actor_id, event_id, now,
                json.dumps(
                    {
                        "previous_attempts": previous_attempts,
                        "manual_retry_count": retry_count,
                        "new_status": "pending",
                    },
                    sort_keys=True,
                ),
            ),
        )
        connection.commit()
        return {
            "tenant_id": tenant_id,
            "event_id": event_id,
            "status": "pending",
            "attempts": 0,
            "manual_retry_count": retry_count,
            "next_attempt_at": None,
            "lease_expires_at": None,
            "message": "Failed job returned to the pending queue. The background worker will retry it.",
        }
    except HTTPException:
        raise
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


@router.get("/bank/network/outbox")
def bank_network_outbox(
    limit: int = Query(default=50, ge=1, le=100),
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require_bank_admin(context)
    return _tenant_snapshot(store, context.tenant_id, limit)


@router.post("/bank/network/outbox/{event_id}/retry")
def retry_bank_network_job(
    event_id: UUID,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require_bank_admin(context)
    return _requeue_failed_job(
        store,
        tenant_id=context.tenant_id,
        event_id=str(event_id),
        actor_id=context.actor_id,
    )


@router.get("/platform/network/outbox")
def platform_network_outbox(
    tenant_id: str | None = None,
    limit: int = Query(default=50, ge=1, le=100),
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require_platform_admin(context)
    if tenant_id:
        return _tenant_snapshot(store, tenant_id, limit)
    return _platform_summary(store)


@router.post("/platform/network/outbox/{tenant_id}/{event_id}/retry")
def retry_platform_network_job(
    tenant_id: str,
    event_id: UUID,
    context: TenantContext = Depends(get_authenticated_tenant),
    store: TenantDataStore = Depends(get_store),
):
    _require_platform_admin(context)
    return _requeue_failed_job(
        store,
        tenant_id=tenant_id,
        event_id=str(event_id),
        actor_id=context.actor_id,
    )
