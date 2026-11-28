from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
import math
from typing import Any

from app.core.events import EventType

CONNECTOR_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9-]{1,62}[a-z0-9]$")
SOURCE_SYSTEM_PATTERN = re.compile(r"^[a-z][a-z0-9._:-]{1,79}$")
NONCE_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,128}$")
TIMESTAMP_PATTERN = re.compile(r"^[0-9]{10,11}$")
SIGNATURE_PATTERN = re.compile(r"^v1=[0-9a-f]{64}$")
SECRET_FINGERPRINT_PATTERN = re.compile(r"^[0-9a-f]{64}$")
DEFAULT_SECRET_ROTATION_OVERLAP_MINUTES = 1440
MAX_SECRET_ROTATION_OVERLAP_MINUTES = 1440
MAX_CLOCK_SKEW_SECONDS = 300
MAX_REQUEST_BYTES = 32 * 1024
NONCE_RETENTION = timedelta(minutes=15)
ALLOWED_BANK_EVENT_TYPES = frozenset({
    EventType.BANKING_TRANSACTION.value,
    EventType.BANKING_ACCOUNT_ACTIVITY.value,
})

_SCHEMA_LOCK = threading.Lock()
_INITIALISED_DATABASES: set[str] = set()


class ConnectorInactive(RuntimeError):
    """Raised when a connector is revoked or its tenant is inactive."""


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def secret_environment_name(connector_id: str) -> str:
    if not CONNECTOR_ID_PATTERN.fullmatch(connector_id):
        raise ValueError("connector_id must use lowercase letters, numbers and hyphens")
    return "FRAUDSHIELD_GATEWAY_SECRET_" + connector_id.upper().replace("-", "_")


def next_secret_environment_name(connector_id: str) -> str:
    """Return the optional overlap slot used during an operator-controlled rotation."""
    return secret_environment_name(connector_id) + "_NEXT"


def gateway_secret_fingerprint(secret: str) -> str:
    """Return a non-reversible SHA-256 fingerprint for secret version matching."""
    if not isinstance(secret, str) or len(secret.encode("utf-8")) < 32:
        raise ValueError("gateway secret must contain at least 32 UTF-8 bytes")
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def connector_secret_candidates(
    connector_id: str,
    connector: dict[str, Any],
    *,
    now: datetime | None = None,
) -> tuple[tuple[int, str], ...]:
    """Return only runtime secrets whose fingerprints match the connector lifecycle.

    Legacy connectors without fingerprint metadata may continue using their
    primary secret, but an untracked _NEXT value is never trusted. They must
    adopt fingerprint tracking before any replacement key can authenticate.
    """
    primary = os.getenv(secret_environment_name(connector_id), "")
    secondary = os.getenv(next_secret_environment_name(connector_id), "")
    active_fingerprint = connector.get("active_secret_fingerprint")
    active_version = int(connector.get("active_secret_version") or 0)

    if not active_fingerprint or active_version < 1:
        # Preserve the established primary key for existing deployments while
        # refusing an untracked secondary value that could otherwise remain
        # valid indefinitely.
        if len(primary.encode("utf-8")) >= 32:
            return ((0, primary),)
        return ()

    candidates: list[tuple[int, str]] = []
    if (
        len(primary.encode("utf-8")) >= 32
        and hmac.compare_digest(gateway_secret_fingerprint(primary), active_fingerprint)
    ):
        candidates.append((active_version, primary))

    pending_fingerprint = connector.get("next_secret_fingerprint")
    pending_version = connector.get("next_secret_version")
    rotation_expires_at = connector.get("rotation_expires_at")
    current_time = (now or utc_now()).isoformat()
    overlap_is_open = bool(
        pending_fingerprint
        and pending_version
        and rotation_expires_at
        and rotation_expires_at > current_time
    )
    if overlap_is_open:
        # During promotion the candidate may be moved from _NEXT into the
        # primary slot before lifecycle metadata is finalized. Accept it from
        # either slot only when its fingerprint matches the recorded candidate.
        for candidate in (primary, secondary):
            if (
                len(candidate.encode("utf-8")) >= 32
                and hmac.compare_digest(
                    gateway_secret_fingerprint(candidate), pending_fingerprint
                )
                and all(candidate != existing for _, existing in candidates)
            ):
                candidates.append((int(pending_version), candidate))
                break
    return tuple(candidates)


def connector_secrets(
    connector_id: str, connector: dict[str, Any] | None = None
) -> tuple[str, ...]:
    """Read usable runtime secrets; metadata-aware callers enforce version and overlap."""
    if connector is not None:
        return tuple(secret for _, secret in connector_secret_candidates(connector_id, connector))
    # Compatibility callers without connector metadata may use only the
    # primary key. The _NEXT slot is trusted only by connector_secret_candidates
    # after its fingerprint and bounded overlap have been verified.
    names = (secret_environment_name(connector_id),)
    values: list[str] = []
    for name in names:
        value = os.getenv(name, "")
        if len(value.encode("utf-8")) >= 32 and value not in values:
            values.append(value)
    return tuple(values)


def connector_secret(connector_id: str) -> str | None:
    """Backward-compatible access to the primary connector secret slot."""
    values = connector_secrets(connector_id)
    return values[0] if values else None


def ensure_gateway_schema(store: Any) -> None:
    if getattr(store, "is_postgres", False):
        # PostgreSQL tables and indexes are created only by numbered migrations.
        return
    database_path = str(store.database_path)
    if database_path in _INITIALISED_DATABASES:
        return
    with _SCHEMA_LOCK:
        if database_path in _INITIALISED_DATABASES:
            return
        connection = store.connect()
        try:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS enterprise_integration_connectors (
                    connector_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    source_system TEXT NOT NULL,
                    allowed_event_types_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active'
                        CHECK(status IN ('active', 'revoked')),
                    provisioned_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    last_seen_at TEXT,
                    revoked_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_gateway_connectors_tenant_status
                    ON enterprise_integration_connectors(tenant_id, status);

                CREATE TABLE IF NOT EXISTS enterprise_gateway_connector_security (
                    connector_id TEXT PRIMARY KEY
                        REFERENCES enterprise_integration_connectors(connector_id),
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    expires_at TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    updated_by TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    active_secret_version INTEGER NOT NULL DEFAULT 0,
                    active_secret_fingerprint TEXT,
                    active_secret_issued_at TEXT,
                    next_secret_version INTEGER,
                    next_secret_fingerprint TEXT,
                    rotation_started_at TEXT,
                    rotation_expires_at TEXT,
                    last_secret_rotated_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_gateway_connector_security_expiry
                    ON enterprise_gateway_connector_security(expires_at, connector_id);

                CREATE TABLE IF NOT EXISTS enterprise_gateway_connector_requests (
                    request_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    connector_id TEXT NOT NULL UNIQUE,
                    label TEXT NOT NULL,
                    source_system TEXT NOT NULL,
                    allowed_event_types_json TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'requested'
                        CHECK(status IN (
                            'requested', 'approved_pending_provisioning', 'rejected'
                        )),
                    requested_by TEXT NOT NULL,
                    requested_at TEXT NOT NULL,
                    reviewed_by TEXT,
                    reviewed_at TEXT,
                    review_note TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_gateway_connector_requests_status
                    ON enterprise_gateway_connector_requests(status, requested_at DESC);

                CREATE INDEX IF NOT EXISTS idx_gateway_connector_requests_tenant
                    ON enterprise_gateway_connector_requests(tenant_id, requested_at DESC);

                CREATE TABLE IF NOT EXISTS enterprise_gateway_nonces (
                    connector_id TEXT NOT NULL
                        REFERENCES enterprise_integration_connectors(connector_id),
                    nonce TEXT NOT NULL,
                    signed_timestamp INTEGER NOT NULL,
                    body_sha256 TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    PRIMARY KEY(connector_id, nonce)
                );

                CREATE INDEX IF NOT EXISTS idx_gateway_nonces_received
                    ON enterprise_gateway_nonces(received_at);

                CREATE TABLE IF NOT EXISTS enterprise_gateway_usage (
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    period TEXT NOT NULL CHECK(period IN ('minute', 'day')),
                    window_key TEXT NOT NULL,
                    request_count INTEGER NOT NULL DEFAULT 0 CHECK(request_count >= 0),
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(tenant_id, period, window_key)
                );

                CREATE INDEX IF NOT EXISTS idx_gateway_usage_updated
                    ON enterprise_gateway_usage(updated_at);

                CREATE TABLE IF NOT EXISTS enterprise_gateway_tenant_limits (
                    tenant_id TEXT PRIMARY KEY REFERENCES enterprise_tenants(tenant_id),
                    requests_per_minute INTEGER NOT NULL CHECK(requests_per_minute BETWEEN 1 AND 1000000),
                    daily_quota INTEGER NOT NULL CHECK(daily_quota BETWEEN 1 AND 1000000000),
                    updated_by TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            # Existing SQLite installations may already have the lease table.
            # Additive column checks make this runtime migration safe and repeatable.
            existing_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(enterprise_gateway_connector_security)"
                ).fetchall()
            }
            lifecycle_columns = {
                "active_secret_version": "INTEGER NOT NULL DEFAULT 0",
                "active_secret_fingerprint": "TEXT",
                "active_secret_issued_at": "TEXT",
                "next_secret_version": "INTEGER",
                "next_secret_fingerprint": "TEXT",
                "rotation_started_at": "TEXT",
                "rotation_expires_at": "TEXT",
                "last_secret_rotated_at": "TEXT",
            }
            for column_name, column_type in lifecycle_columns.items():
                if column_name not in existing_columns:
                    connection.execute(
                        f"ALTER TABLE enterprise_gateway_connector_security "
                        f"ADD COLUMN {column_name} {column_type}"
                    )
            connection.commit()
            _INITIALISED_DATABASES.add(database_path)
        finally:
            connection.close()

def connector_validity_days(value: int | None = None) -> int:
    """Return the configured sandbox connector lifetime (1–365 days)."""
    if value is None:
        raw = os.getenv("FRAUDSHIELD_GATEWAY_CONNECTOR_TTL_DAYS", "90").strip()
        try:
            value = int(raw)
        except ValueError:
            raise ValueError("FRAUDSHIELD_GATEWAY_CONNECTOR_TTL_DAYS must be an integer") from None
    if type(value) is not int or not 1 <= value <= 365:
        raise ValueError("connector validity must be between 1 and 365 days")
    return value


def register_connector(
    store: Any,
    *,
    connector_id: str,
    tenant_id: str,
    source_system: str,
    provisioned_by: str,
    allowed_event_types: tuple[str, ...] = tuple(sorted(ALLOWED_BANK_EVENT_TYPES)),
    validity_days: int | None = None,
    request_id: str | None = None,
    secret_fingerprint: str | None = None,
) -> dict[str, Any]:
    if not CONNECTOR_ID_PATTERN.fullmatch(connector_id):
        raise ValueError("connector_id must be 3–64 lowercase letters, numbers or hyphens")
    if not SOURCE_SYSTEM_PATTERN.fullmatch(source_system):
        raise ValueError("source_system must be a short lowercase system identifier")
    if not provisioned_by.strip() or len(provisioned_by) > 128:
        raise ValueError("provisioned_by is required and must be at most 128 characters")
    if not allowed_event_types or any(value not in ALLOWED_BANK_EVENT_TYPES for value in allowed_event_types):
        raise ValueError("only approved banking event types can be enabled on a bank connector")
    if len(set(allowed_event_types)) != len(allowed_event_types):
        raise ValueError("allowed_event_types must not contain duplicates")
    if request_id is not None and (
        not isinstance(request_id, str) or not request_id.strip() or len(request_id) > 128
    ):
        raise ValueError("request_id must be a non-empty identifier of at most 128 characters")

    lifetime_days = connector_validity_days(validity_days)
    if secret_fingerprint is not None and not SECRET_FINGERPRINT_PATTERN.fullmatch(secret_fingerprint):
        raise ValueError("secret_fingerprint must be a lowercase SHA-256 hex digest")
    ensure_gateway_schema(store)
    now = utc_now().isoformat()
    connection = store.connect()
    try:
        tenant = connection.execute(
            "SELECT status FROM enterprise_tenants WHERE tenant_id=?",
            (tenant_id,),
        ).fetchone()
        if tenant is None or tenant["status"] != "active":
            raise ValueError("an active tenant must exist before a connector can be registered")
        try:
            connection.execute(
                """
                INSERT INTO enterprise_integration_connectors(
                    connector_id, tenant_id, source_system, allowed_event_types_json,
                    status, provisioned_by, created_at
                ) VALUES(?, ?, ?, ?, 'active', ?, ?)
                """,
                (
                    connector_id, tenant_id, source_system,
                    json.dumps(sorted(allowed_event_types)), provisioned_by.strip(), now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            raise ValueError("connector_id already exists") from exc
        expires_at = (utc_now() + timedelta(days=lifetime_days)).isoformat()
        connection.execute(
            """
            INSERT INTO enterprise_gateway_connector_security(
                connector_id, tenant_id, expires_at, created_by, updated_by, updated_at,
                active_secret_version, active_secret_fingerprint, active_secret_issued_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                connector_id, tenant_id, expires_at, provisioned_by.strip(),
                provisioned_by.strip(), now,
                1 if secret_fingerprint else 0,
                secret_fingerprint,
                now if secret_fingerprint else None,
            ),
        )
        connection.execute(
            """
            INSERT INTO enterprise_tenant_audit(
                tenant_id, actor_id, action, entity_ref, occurred_at, details_json
            ) VALUES(?, ?, 'GATEWAY_CONNECTOR_PROVISIONED', ?, ?, ?)
            """,
            (
                tenant_id, provisioned_by.strip(), connector_id, now,
                json.dumps({
                    "source_system": source_system,
                    "allowed_event_types": sorted(allowed_event_types),
                    "expires_at": expires_at,
                    "validity_days": lifetime_days,
                    "secret_storage": "external_secret_manager",
                    "initial_secret_version": 1 if secret_fingerprint else None,
                    **({"request_id": request_id} if request_id else {}),
                }, sort_keys=True),
            ),
        )
        if secret_fingerprint:
            connection.execute(
                """
                INSERT INTO enterprise_tenant_audit(
                    tenant_id, actor_id, action, entity_ref, occurred_at, details_json
                ) VALUES(?, ?, 'GATEWAY_SECRET_ISSUED', ?, ?, ?)
                """,
                (
                    tenant_id, provisioned_by.strip(), connector_id, now,
                    json.dumps({
                        "key_version": 1,
                        "fingerprint_prefix": secret_fingerprint[:16],
                        "delivery": "one_time_local_operator_output",
                        "storage": "external_runtime_secret_manager",
                    }, sort_keys=True),
                ),
            )
        connection.commit()
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()
    return {
        "connector_id": connector_id,
        "tenant_id": tenant_id,
        "source_system": source_system,
        "allowed_event_types": sorted(allowed_event_types),
        "status": "active",
        "created_at": now,
        "expires_at": expires_at,
        "validity_days": lifetime_days,
        "active_secret_version": 1 if secret_fingerprint else None,
        "secret_environment_variable": secret_environment_name(connector_id),
        "secret_storage": "not stored in application database; inject through a secret manager",
    }


def get_active_connector(store: Any, connector_id: str) -> dict[str, Any] | None:
    if not CONNECTOR_ID_PATTERN.fullmatch(connector_id):
        return None
    ensure_gateway_schema(store)
    connection = store.connect()
    try:
        row = connection.execute(
            """
            SELECT c.connector_id, c.tenant_id, c.source_system,
                   c.allowed_event_types_json, c.status, c.created_at, c.last_seen_at,
                   s.expires_at, s.active_secret_version, s.active_secret_fingerprint,
                   s.active_secret_issued_at, s.next_secret_version,
                   s.next_secret_fingerprint, s.rotation_started_at,
                   s.rotation_expires_at, s.last_secret_rotated_at
            FROM enterprise_integration_connectors c
            JOIN enterprise_tenants t ON t.tenant_id=c.tenant_id
            LEFT JOIN enterprise_gateway_connector_security s
              ON s.connector_id=c.connector_id AND s.tenant_id=c.tenant_id
            WHERE c.connector_id=? AND c.status='active' AND t.status='active'
              AND (s.expires_at IS NULL OR s.expires_at>?)
            """,
            (connector_id, utc_now().isoformat()),
        ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["allowed_event_types"] = json.loads(result.pop("allowed_event_types_json"))
        return result
    finally:
        connection.close()


def list_connectors(store: Any, tenant_id: str) -> list[dict[str, Any]]:
    ensure_gateway_schema(store)
    now = utc_now().isoformat()
    connection = store.connect()
    try:
        rows = connection.execute(
            """
            SELECT c.connector_id, c.source_system, c.allowed_event_types_json,
                   c.status, c.created_at, c.last_seen_at, c.revoked_at,
                   s.expires_at, s.active_secret_version, s.active_secret_fingerprint,
                   s.active_secret_issued_at, s.next_secret_version,
                   s.next_secret_fingerprint,
                   s.rotation_started_at, s.rotation_expires_at,
                   s.last_secret_rotated_at
            FROM enterprise_integration_connectors c
            LEFT JOIN enterprise_gateway_connector_security s
              ON s.connector_id=c.connector_id AND s.tenant_id=c.tenant_id
            WHERE c.tenant_id=?
            ORDER BY c.created_at DESC, c.connector_id
            """,
            (tenant_id,),
        ).fetchall()
        items = []
        for row in rows:
            item = {
                **{key: row[key] for key in (
                    "connector_id", "source_system", "status", "created_at",
                    "last_seen_at", "revoked_at", "expires_at",
                    "active_secret_version", "active_secret_fingerprint",
                    "active_secret_issued_at", "next_secret_version",
                    "next_secret_fingerprint", "rotation_started_at",
                    "rotation_expires_at", "last_secret_rotated_at",
                )},
                "rotation_pending": bool(
                    row["next_secret_version"]
                    and row["rotation_expires_at"]
                    and row["rotation_expires_at"] > now
                ),
                "registered_status": row["status"],
                "allowed_event_types": json.loads(row["allowed_event_types_json"]),
            }
            if row["status"] == "active" and row["expires_at"] and row["expires_at"] <= now:
                item["status"] = "expired"
            items.append(item)
        return items
    finally:
        connection.close()


def list_all_connectors(store: Any) -> list[dict[str, Any]]:
    """Platform-only inventory across tenants; never returns HMAC secret values."""
    ensure_gateway_schema(store)
    now = utc_now().isoformat()
    connection = store.connect()
    try:
        rows = connection.execute(
            """
            SELECT c.connector_id, c.tenant_id, t.display_name AS tenant_display_name,
                   c.source_system, c.allowed_event_types_json, c.status,
                   c.created_at, c.last_seen_at, c.revoked_at, s.expires_at,
                   s.active_secret_version, s.active_secret_fingerprint,
                   s.active_secret_issued_at, s.next_secret_version,
                   s.next_secret_fingerprint,
                   s.rotation_started_at, s.rotation_expires_at,
                   s.last_secret_rotated_at
            FROM enterprise_integration_connectors c
            JOIN enterprise_tenants t ON t.tenant_id=c.tenant_id
            LEFT JOIN enterprise_gateway_connector_security s
              ON s.connector_id=c.connector_id AND s.tenant_id=c.tenant_id
            ORDER BY COALESCE(s.expires_at, '9999-12-31T23:59:59+00:00'),
                     t.display_name, c.connector_id
            """
        ).fetchall()
        items = []
        for row in rows:
            status = row["status"]
            if status == "active" and row["expires_at"] and row["expires_at"] <= now:
                status = "expired"
            items.append({
                "connector_id": row["connector_id"],
                "tenant_id": row["tenant_id"],
                "tenant_display_name": row["tenant_display_name"],
                "source_system": row["source_system"],
                "allowed_event_types": json.loads(row["allowed_event_types_json"]),
                "status": status,
                "registered_status": row["status"],
                "created_at": row["created_at"],
                "last_seen_at": row["last_seen_at"],
                "revoked_at": row["revoked_at"],
                "expires_at": row["expires_at"],
                "active_secret_version": row["active_secret_version"],
                "active_secret_fingerprint": row["active_secret_fingerprint"],
                "active_secret_issued_at": row["active_secret_issued_at"],
                "next_secret_version": row["next_secret_version"],
                "next_secret_fingerprint": row["next_secret_fingerprint"],
                "rotation_started_at": row["rotation_started_at"],
                "rotation_expires_at": row["rotation_expires_at"],
                "last_secret_rotated_at": row["last_secret_rotated_at"],
                "rotation_pending": bool(
                    row["next_secret_version"]
                    and row["rotation_expires_at"]
                    and row["rotation_expires_at"] > now
                ),
            })
        return items
    finally:
        connection.close()


def renew_gateway_connector(
    store: Any,
    *,
    connector_id: str,
    actor_id: str,
    validity_days: int = 90,
    review_note: str = "",
) -> dict[str, Any] | None:
    """Renew an active or expired connector lease; revoked connectors stay revoked."""
    if not CONNECTOR_ID_PATTERN.fullmatch(connector_id):
        raise ValueError("connector_id format is invalid")
    if not actor_id.strip() or len(actor_id) > 128:
        raise ValueError("actor_id is required and must be at most 128 characters")
    if not isinstance(review_note, str) or len(review_note) > 1000:
        raise ValueError("review_note must be at most 1000 characters")
    lifetime_days = connector_validity_days(validity_days)
    ensure_gateway_schema(store)
    now_dt = utc_now()
    now = now_dt.isoformat()
    expires_at = (now_dt + timedelta(days=lifetime_days)).isoformat()
    connection = store.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """
            SELECT c.tenant_id, c.status, t.status AS tenant_status
            FROM enterprise_integration_connectors c
            JOIN enterprise_tenants t ON t.tenant_id=c.tenant_id
            WHERE c.connector_id=?
            """,
            (connector_id,),
        ).fetchone()
        if row is None or row["status"] != "active" or row["tenant_status"] != "active":
            connection.rollback()
            return None
        tenant_id = row["tenant_id"]
        connection.execute(
            """
            INSERT INTO enterprise_gateway_connector_security(
                connector_id, tenant_id, expires_at, created_by, updated_by, updated_at
            ) VALUES(?, ?, ?, ?, ?, ?)
            ON CONFLICT(connector_id) DO UPDATE SET
                expires_at=excluded.expires_at,
                updated_by=excluded.updated_by,
                updated_at=excluded.updated_at
            """,
            (connector_id, tenant_id, expires_at, actor_id.strip(), actor_id.strip(), now),
        )
        connection.execute(
            """
            INSERT INTO enterprise_tenant_audit(
                tenant_id, actor_id, action, entity_ref, occurred_at, details_json
            ) VALUES(?, ?, 'GATEWAY_CONNECTOR_RENEWED', ?, ?, ?)
            """,
            (
                tenant_id, actor_id.strip(), connector_id, now,
                json.dumps({
                    "validity_days": lifetime_days,
                    "expires_at": expires_at,
                    "review_note": review_note.strip(),
                }, sort_keys=True),
            ),
        )
        connection.commit()
        return {
            "connector_id": connector_id,
            "tenant_id": tenant_id,
            "status": "active",
            "validity_days": lifetime_days,
            "expires_at": expires_at,
            "renewed_by": actor_id.strip(),
            "renewed_at": now,
        }
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def prepare_gateway_secret_rotation(
    store: Any,
    *,
    connector_id: str,
    actor_id: str,
    active_secret_fingerprint: str,
    candidate_secret_fingerprint: str,
    overlap_minutes: int = DEFAULT_SECRET_ROTATION_OVERLAP_MINUTES,
    review_note: str = "",
) -> dict[str, Any]:
    """Register a new secret fingerprint and bounded overlap without storing a secret."""
    if not CONNECTOR_ID_PATTERN.fullmatch(connector_id):
        raise ValueError("connector_id format is invalid")
    if not actor_id.strip() or len(actor_id) > 128:
        raise ValueError("actor_id is required and must be at most 128 characters")
    if not SECRET_FINGERPRINT_PATTERN.fullmatch(active_secret_fingerprint):
        raise ValueError("active secret fingerprint is invalid")
    if not SECRET_FINGERPRINT_PATTERN.fullmatch(candidate_secret_fingerprint):
        raise ValueError("candidate secret fingerprint is invalid")
    if hmac.compare_digest(active_secret_fingerprint, candidate_secret_fingerprint):
        raise ValueError("rotation candidate must differ from the active secret")
    if type(overlap_minutes) is not int or not 5 <= overlap_minutes <= MAX_SECRET_ROTATION_OVERLAP_MINUTES:
        raise ValueError("overlap_minutes must be between 5 and 1440")
    if not isinstance(review_note, str) or len(review_note) > 1000:
        raise ValueError("review_note must be a string of at most 1000 characters")

    ensure_gateway_schema(store)
    now_dt = utc_now()
    now = now_dt.isoformat()
    expires_at = (now_dt + timedelta(minutes=overlap_minutes)).isoformat()
    connection = store.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """
            SELECT c.tenant_id, c.status, t.status AS tenant_status,
                   s.expires_at, s.active_secret_version, s.active_secret_fingerprint,
                   s.next_secret_version, s.next_secret_fingerprint, s.rotation_expires_at
            FROM enterprise_integration_connectors c
            JOIN enterprise_tenants t ON t.tenant_id=c.tenant_id
            LEFT JOIN enterprise_gateway_connector_security s
              ON s.connector_id=c.connector_id AND s.tenant_id=c.tenant_id
            WHERE c.connector_id=?
            """,
            (connector_id,),
        ).fetchone()
        if (
            row is None
            or row["status"] != "active"
            or row["tenant_status"] != "active"
            or (row["expires_at"] and row["expires_at"] <= now)
        ):
            connection.rollback()
            raise ValueError("an active, unexpired connector is required for key rotation")

        active_version = int(row["active_secret_version"] or 0)
        stored_active_fingerprint = row["active_secret_fingerprint"]
        if active_version >= 1 and stored_active_fingerprint:
            if not hmac.compare_digest(stored_active_fingerprint, active_secret_fingerprint):
                connection.rollback()
                raise ValueError("current runtime primary secret does not match the recorded active key")
        else:
            # One-time adoption for connectors provisioned before fingerprint tracking.
            active_version = 1
            # Older connectors may predate the lease table's per-connector rows.
            # Adopting them into tracked rotation creates a managed lease now.
            adoption_expiry = (
                now_dt + timedelta(days=connector_validity_days())
            ).isoformat()
            connection.execute(
                """
                INSERT INTO enterprise_gateway_connector_security(
                    connector_id, tenant_id, expires_at, created_by, updated_by,
                    updated_at, active_secret_version, active_secret_fingerprint,
                    active_secret_issued_at
                ) VALUES(?, ?, ?, ?, ?, ?, 1, ?, ?)
                ON CONFLICT(connector_id) DO UPDATE SET
                    active_secret_version=1,
                    active_secret_fingerprint=excluded.active_secret_fingerprint,
                    active_secret_issued_at=COALESCE(
                        enterprise_gateway_connector_security.active_secret_issued_at,
                        excluded.active_secret_issued_at
                    ),
                    updated_by=excluded.updated_by,
                    updated_at=excluded.updated_at
                """,
                (
                    connector_id, row["tenant_id"], adoption_expiry,
                    actor_id.strip(), actor_id.strip(), now,
                    active_secret_fingerprint, now,
                ),
            )
            connection.execute(
                """
                INSERT INTO enterprise_tenant_audit(
                    tenant_id, actor_id, action, entity_ref, occurred_at, details_json
                ) VALUES(?, ?, 'GATEWAY_SECRET_TRACKED', ?, ?, ?)
                """,
                (
                    row["tenant_id"], actor_id.strip(), connector_id, now,
                    json.dumps({
                        "key_version": 1,
                        "fingerprint_prefix": active_secret_fingerprint[:16],
                        "source": "legacy_connector_adoption_during_rotation",
                    }, sort_keys=True),
                ),
            )

        pending_fingerprint = row["next_secret_fingerprint"]
        pending_expiry = row["rotation_expires_at"]
        if pending_fingerprint and pending_expiry and pending_expiry > now:
            connection.rollback()
            raise ValueError("a connector key rotation is already pending")
        if pending_fingerprint and pending_expiry and pending_expiry <= now:
            connection.execute(
                """
                INSERT INTO enterprise_tenant_audit(
                    tenant_id, actor_id, action, entity_ref, occurred_at, details_json
                ) VALUES(?, ?, 'GATEWAY_SECRET_ROTATION_EXPIRED', ?, ?, ?)
                """,
                (
                    row["tenant_id"], actor_id.strip(), connector_id, now,
                    json.dumps({
                        "key_version": int(row["next_secret_version"] or active_version + 1),
                        "overlap_expired_at": pending_expiry,
                        "candidate_fingerprint_prefix": pending_fingerprint[:16],
                    }, sort_keys=True),
                ),
            )

        next_version = active_version + 1
        connection.execute(
            """
            UPDATE enterprise_gateway_connector_security
            SET active_secret_version=?, active_secret_fingerprint=?,
                next_secret_version=?, next_secret_fingerprint=?,
                rotation_started_at=?, rotation_expires_at=?,
                updated_by=?, updated_at=?
            WHERE connector_id=? AND tenant_id=?
            """,
            (
                active_version, active_secret_fingerprint,
                next_version, candidate_secret_fingerprint,
                now, expires_at, actor_id.strip(), now,
                connector_id, row["tenant_id"],
            ),
        )
        connection.execute(
            """
            INSERT INTO enterprise_tenant_audit(
                tenant_id, actor_id, action, entity_ref, occurred_at, details_json
            ) VALUES(?, ?, 'GATEWAY_SECRET_ROTATION_PREPARED', ?, ?, ?)
            """,
            (
                row["tenant_id"], actor_id.strip(), connector_id, now,
                json.dumps({
                    "active_key_version": active_version,
                    "candidate_key_version": next_version,
                    "active_fingerprint_prefix": active_secret_fingerprint[:16],
                    "candidate_fingerprint_prefix": candidate_secret_fingerprint[:16],
                    "overlap_started_at": now,
                    "overlap_expires_at": expires_at,
                    "overlap_minutes": overlap_minutes,
                    "candidate_storage": "external_runtime_secret_manager",
                    "candidate_delivery": "one_time_operator_output",
                    "review_note": review_note.strip(),
                }, sort_keys=True),
            ),
        )
        connection.commit()
        return {
            "connector_id": connector_id,
            "tenant_id": row["tenant_id"],
            "active_key_version": active_version,
            "candidate_key_version": next_version,
            "rotation_started_at": now,
            "rotation_expires_at": expires_at,
            "overlap_minutes": overlap_minutes,
        }
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def finalize_gateway_secret_rotation(
    store: Any,
    *,
    connector_id: str,
    actor_id: str,
    promoted_secret_fingerprint: str,
    review_note: str = "",
    bank_adapter_confirmed: bool = False,
) -> dict[str, Any]:
    """Promote the pending key only when the runtime primary matches its fingerprint."""
    if not CONNECTOR_ID_PATTERN.fullmatch(connector_id):
        raise ValueError("connector_id format is invalid")
    if not actor_id.strip() or len(actor_id) > 128:
        raise ValueError("actor_id is required and must be at most 128 characters")
    if not SECRET_FINGERPRINT_PATTERN.fullmatch(promoted_secret_fingerprint):
        raise ValueError("promoted secret fingerprint is invalid")
    if not isinstance(review_note, str) or len(review_note) > 1000:
        raise ValueError("review_note must be a string of at most 1000 characters")
    if type(bank_adapter_confirmed) is not bool:
        raise ValueError("bank_adapter_confirmed must be a boolean")

    ensure_gateway_schema(store)
    now_dt = utc_now()
    now = now_dt.isoformat()
    connection = store.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """
            SELECT c.tenant_id, c.status, t.status AS tenant_status,
                   s.expires_at, s.active_secret_version, s.next_secret_version,
                   s.next_secret_fingerprint, s.rotation_expires_at
            FROM enterprise_integration_connectors c
            JOIN enterprise_tenants t ON t.tenant_id=c.tenant_id
            JOIN enterprise_gateway_connector_security s
              ON s.connector_id=c.connector_id AND s.tenant_id=c.tenant_id
            WHERE c.connector_id=?
            """,
            (connector_id,),
        ).fetchone()
        if (
            row is None
            or row["status"] != "active"
            or row["tenant_status"] != "active"
            or (row["expires_at"] and row["expires_at"] <= now)
        ):
            connection.rollback()
            raise ValueError("an active, unexpired connector is required to finalize key rotation")
        if not row["next_secret_fingerprint"] or not row["next_secret_version"]:
            connection.rollback()
            raise ValueError("no pending connector secret rotation exists")
        if not row["rotation_expires_at"] or row["rotation_expires_at"] <= now:
            connection.rollback()
            raise ValueError("rotation overlap has expired; prepare a new candidate key")
        if not hmac.compare_digest(
            row["next_secret_fingerprint"], promoted_secret_fingerprint
        ):
            connection.rollback()
            raise ValueError("runtime primary secret does not match the pending rotation candidate")

        new_version = int(row["next_secret_version"])
        connection.execute(
            """
            UPDATE enterprise_gateway_connector_security
            SET active_secret_version=?, active_secret_fingerprint=?,
                active_secret_issued_at=?, next_secret_version=NULL,
                next_secret_fingerprint=NULL, rotation_started_at=NULL,
                rotation_expires_at=NULL, last_secret_rotated_at=?,
                updated_by=?, updated_at=?
            WHERE connector_id=? AND tenant_id=?
            """,
            (
                new_version, promoted_secret_fingerprint, now, now,
                actor_id.strip(), now, connector_id, row["tenant_id"],
            ),
        )
        connection.execute(
            """
            INSERT INTO enterprise_tenant_audit(
                tenant_id, actor_id, action, entity_ref, occurred_at, details_json
            ) VALUES(?, ?, 'GATEWAY_SECRET_ROTATED', ?, ?, ?)
            """,
            (
                row["tenant_id"], actor_id.strip(), connector_id, now,
                json.dumps({
                    "previous_key_version": int(row["active_secret_version"] or 0),
                    "active_key_version": new_version,
                    "fingerprint_prefix": promoted_secret_fingerprint[:16],
                    "old_key_retired": True,
                    "bank_adapter_confirmed": bank_adapter_confirmed,
                    "review_note": review_note.strip(),
                }, sort_keys=True),
            ),
        )
        connection.commit()
        return {
            "connector_id": connector_id,
            "tenant_id": row["tenant_id"],
            "active_key_version": new_version,
            "last_secret_rotated_at": now,
            "rotation_pending": False,
        }
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def revoke_connector(
    store: Any,
    *,
    tenant_id: str,
    connector_id: str,
    actor_id: str,
    audit_details: dict[str, Any] | None = None,
) -> bool:
    ensure_gateway_schema(store)
    now = utc_now().isoformat()
    connection = store.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            """
            SELECT c.connector_id, s.active_secret_version, s.next_secret_version,
                   s.rotation_expires_at
            FROM enterprise_integration_connectors c
            LEFT JOIN enterprise_gateway_connector_security s
              ON s.connector_id=c.connector_id AND s.tenant_id=c.tenant_id
            WHERE c.tenant_id=? AND c.connector_id=? AND c.status='active'
            """,
            (tenant_id, connector_id),
        ).fetchone()
        if row is None:
            connection.rollback()
            return False
        connection.execute(
            """
            UPDATE enterprise_integration_connectors
            SET status='revoked', revoked_at=?
            WHERE tenant_id=? AND connector_id=?
            """,
            (now, tenant_id, connector_id),
        )
        connection.execute(
            """
            INSERT INTO enterprise_tenant_audit(
                tenant_id, actor_id, action, entity_ref, occurred_at, details_json
            ) VALUES(?, ?, 'GATEWAY_CONNECTOR_REVOKED', ?, ?, ?)
            """,
            (
                tenant_id, actor_id, connector_id, now,
                json.dumps({
                    "active_key_version": row["active_secret_version"],
                    "pending_key_version": row["next_secret_version"],
                    "pending_rotation_expires_at": row["rotation_expires_at"],
                    "runtime_secret_cleanup_required": True,
                    **(audit_details or {}),
                }, sort_keys=True),
            ),
        )
        # A revoked connector cannot rotate. Clear only the pending metadata;
        # the primary fingerprint remains as historical audit context.
        connection.execute(
            """
            UPDATE enterprise_gateway_connector_security
            SET next_secret_version=NULL, next_secret_fingerprint=NULL,
                rotation_started_at=NULL, rotation_expires_at=NULL,
                updated_by=?, updated_at=?
            WHERE connector_id=? AND tenant_id=?
            """,
            (actor_id, now, connector_id, tenant_id),
        )
        connection.commit()
        return True
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def reserve_nonce(
    store: Any,
    *,
    connector_id: str,
    nonce: str,
    timestamp: int,
    body: bytes,
) -> bool:
    """Atomically reserve a signed nonce; False means it has already been seen."""
    if not NONCE_PATTERN.fullmatch(nonce):
        raise ValueError("nonce format is invalid")
    ensure_gateway_schema(store)
    now = utc_now()
    connection = store.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        active = connection.execute(
            """
            SELECT c.tenant_id
            FROM enterprise_integration_connectors c
            JOIN enterprise_tenants t ON t.tenant_id=c.tenant_id
            LEFT JOIN enterprise_gateway_connector_security s
              ON s.connector_id=c.connector_id AND s.tenant_id=c.tenant_id
            WHERE c.connector_id=? AND c.status='active' AND t.status='active'
              AND (s.expires_at IS NULL OR s.expires_at>?)
            """,
            (connector_id, now.isoformat()),
        ).fetchone()
        if active is None:
            connection.rollback()
            raise ConnectorInactive("connector or tenant is no longer active")
        cutoff = (now - NONCE_RETENTION).isoformat()
        connection.execute(
            "DELETE FROM enterprise_gateway_nonces WHERE connector_id=? AND received_at<?",
            (connector_id, cutoff),
        )
        try:
            connection.execute(
                """
                INSERT INTO enterprise_gateway_nonces(
                    connector_id, nonce, signed_timestamp, body_sha256, received_at
                ) VALUES(?, ?, ?, ?, ?)
                """,
                (
                    connector_id, nonce, timestamp,
                    hashlib.sha256(body).hexdigest(), now.isoformat(),
                ),
            )
        except sqlite3.IntegrityError:
            connection.rollback()
            return False
        connection.commit()
        return True
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()

def record_gateway_ingestion(
    store: Any,
    *,
    tenant_id: str,
    connector_id: str,
    event_id: str,
    event_type: str,
    duplicate: bool,
    key_version: int | None = None,
) -> None:
    now = utc_now().isoformat()
    connection = store.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        connection.execute(
            """
            UPDATE enterprise_integration_connectors
            SET last_seen_at=?
            WHERE tenant_id=? AND connector_id=? AND status='active'
            """,
            (now, tenant_id, connector_id),
        )
        connection.execute(
            """
            INSERT INTO enterprise_tenant_audit(
                tenant_id, actor_id, action, entity_ref, occurred_at, details_json
            ) VALUES(?, ?, 'GATEWAY_EVENT_ACCEPTED', ?, ?, ?)
            """,
            (
                tenant_id, f"connector:{connector_id}", event_id, now,
                json.dumps({
                    "connector_id": connector_id,
                    "event_type": event_type,
                    "duplicate": duplicate,
                    "key_version": key_version,
                }, sort_keys=True),
            ),
        )
        connection.commit()
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def record_gateway_replay_attempt(
    store: Any,
    *,
    tenant_id: str,
    connector_id: str,
    event_id: str,
    nonce: str,
    body: bytes,
) -> None:
    """Audit authenticated nonce replays without storing the raw nonce or body."""
    now = utc_now().isoformat()
    connection = store.connect()
    try:
        connection.execute(
            """
            INSERT INTO enterprise_tenant_audit(
                tenant_id, actor_id, action, entity_ref, occurred_at, details_json
            ) VALUES(?, ?, 'GATEWAY_REPLAY_REJECTED', ?, ?, ?)
            """,
            (
                tenant_id,
                f"connector:{connector_id}",
                event_id,
                now,
                json.dumps({
                    "connector_id": connector_id,
                    "nonce_fingerprint": hashlib.sha256(nonce.encode("utf-8")).hexdigest()[:16],
                    "body_sha256": hashlib.sha256(body).hexdigest(),
                }, sort_keys=True),
            ),
        )
        connection.commit()
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def signing_bytes(
    *, method: str, path: str, timestamp: str, nonce: str, body: bytes
) -> bytes:
    prefix = f"{method.upper()}\n{path}\n{timestamp}\n{nonce}\n".encode("utf-8")
    return prefix + body


def sign_request(
    secret: str,
    *,
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    body: bytes,
) -> str:
    digest = hmac.new(
        secret.encode("utf-8"),
        signing_bytes(method=method, path=path, timestamp=timestamp, nonce=nonce, body=body),
        hashlib.sha256,
    ).hexdigest()
    return f"v1={digest}"


def verify_request_signature(
    secret: str,
    supplied_signature: str,
    *,
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    body: bytes,
) -> bool:
    if not SIGNATURE_PATTERN.fullmatch(supplied_signature):
        return False
    expected = sign_request(
        secret, method=method, path=path, timestamp=timestamp, nonce=nonce, body=body
    )
    return hmac.compare_digest(expected, supplied_signature)


def verify_connector_signature(
    connector_id: str,
    connector: dict[str, Any],
    supplied_signature: str,
    *,
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    body: bytes,
) -> int | None:
    """Return the matching key version, or None when no currently valid key matches."""
    for key_version, secret in connector_secret_candidates(connector_id, connector):
        if verify_request_signature(
            secret,
            supplied_signature,
            method=method,
            path=path,
            timestamp=timestamp,
            nonce=nonce,
            body=body,
        ):
            return key_version
    return None


def timestamp_is_fresh(timestamp: str, *, now_epoch: int | None = None) -> bool:
    if not TIMESTAMP_PATTERN.fullmatch(timestamp):
        return False
    supplied = int(timestamp)
    current = int(now_epoch if now_epoch is not None else utc_now().timestamp())
    return abs(current - supplied) <= MAX_CLOCK_SKEW_SECONDS


DEFAULT_GATEWAY_REQUESTS_PER_MINUTE = 600
DEFAULT_GATEWAY_DAILY_QUOTA = 100_000


class GatewayRateLimitExceeded(RuntimeError):
    """Authenticated gateway traffic exceeded a connector's configured quota."""

    def __init__(
        self,
        *,
        scope: str,
        limit: int,
        retry_after_seconds: int,
        reset_at: str | None = None,
    ) -> None:
        self.scope = scope
        self.limit = limit
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        self.reset_at = reset_at
        super().__init__(f"Gateway {scope} limit exceeded")


def _positive_environment_limit(name: str, default: int, maximum: int) -> int:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    if not raw.isascii() or not raw.isdecimal():
        raise ValueError(f"{name} must be a positive integer")
    value = int(raw)
    if value < 1 or value > maximum:
        raise ValueError(f"{name} must be between 1 and {maximum}")
    return value


def gateway_request_limits() -> tuple[int, int]:
    """Return deployment-wide upper bounds for institution-specific policies."""
    requests_per_minute = _positive_environment_limit(
        "FRAUDSHIELD_GATEWAY_REQUESTS_PER_MINUTE",
        DEFAULT_GATEWAY_REQUESTS_PER_MINUTE,
        1_000_000,
    )
    daily_quota = _positive_environment_limit(
        "FRAUDSHIELD_GATEWAY_DAILY_QUOTA",
        DEFAULT_GATEWAY_DAILY_QUOTA,
        1_000_000_000,
    )
    return requests_per_minute, daily_quota


def get_gateway_limit_policy(store: Any, tenant_id: str) -> dict[str, Any]:
    """Return the tenant's configured policy, effective limits and platform ceilings."""
    ceiling_minute, ceiling_daily = gateway_request_limits()
    ensure_gateway_schema(store)
    connection = store.connect()
    try:
        row = connection.execute(
            """
            SELECT requests_per_minute, daily_quota, updated_by, updated_at
            FROM enterprise_gateway_tenant_limits
            WHERE tenant_id=?
            """,
            (tenant_id,),
        ).fetchone()
    finally:
        connection.close()

    configured_minute = int(row["requests_per_minute"]) if row else ceiling_minute
    configured_daily = int(row["daily_quota"]) if row else ceiling_daily
    return {
        "tenant_id": tenant_id,
        "source": "tenant_policy" if row else "platform_default",
        "configured": {
            "requests_per_minute": configured_minute,
            "daily_quota": configured_daily,
            "updated_by": row["updated_by"] if row else None,
            "updated_at": row["updated_at"] if row else None,
        },
        "effective": {
            "requests_per_minute": min(configured_minute, ceiling_minute),
            "daily_quota": min(configured_daily, ceiling_daily),
        },
        "platform_ceiling": {
            "requests_per_minute": ceiling_minute,
            "daily_quota": ceiling_daily,
        },
    }


def set_gateway_limit_policy(
    store: Any,
    *,
    tenant_id: str,
    actor_id: str,
    requests_per_minute: int,
    daily_quota: int,
) -> dict[str, Any]:
    """Set a tenant-specific limit no higher than the deployment-approved ceilings."""
    if type(requests_per_minute) is not int or not 1 <= requests_per_minute <= 1_000_000:
        raise ValueError("requests_per_minute must be an integer between 1 and 1000000")
    if type(daily_quota) is not int or not 1 <= daily_quota <= 1_000_000_000:
        raise ValueError("daily_quota must be an integer between 1 and 1000000000")
    ceiling_minute, ceiling_daily = gateway_request_limits()
    if requests_per_minute > ceiling_minute:
        raise ValueError(
            f"requests_per_minute cannot exceed the platform ceiling of {ceiling_minute}"
        )
    if daily_quota > ceiling_daily:
        raise ValueError(f"daily_quota cannot exceed the platform ceiling of {ceiling_daily}")
    if not actor_id.strip() or len(actor_id) > 128:
        raise ValueError("actor_id is required and must be at most 128 characters")

    ensure_gateway_schema(store)
    now = utc_now().isoformat()
    connection = store.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        tenant = connection.execute(
            "SELECT status FROM enterprise_tenants WHERE tenant_id=?",
            (tenant_id,),
        ).fetchone()
        if tenant is None or tenant["status"] != "active":
            raise ValueError("an active tenant must exist before its gateway policy can be changed")
        previous = connection.execute(
            """
            SELECT requests_per_minute, daily_quota
            FROM enterprise_gateway_tenant_limits
            WHERE tenant_id=?
            """,
            (tenant_id,),
        ).fetchone()
        connection.execute(
            """
            INSERT INTO enterprise_gateway_tenant_limits(
                tenant_id, requests_per_minute, daily_quota, updated_by, updated_at
            ) VALUES(?, ?, ?, ?, ?)
            ON CONFLICT(tenant_id) DO UPDATE SET
                requests_per_minute=excluded.requests_per_minute,
                daily_quota=excluded.daily_quota,
                updated_by=excluded.updated_by,
                updated_at=excluded.updated_at
            """,
            (tenant_id, requests_per_minute, daily_quota, actor_id.strip(), now),
        )
        connection.execute(
            """
            INSERT INTO enterprise_tenant_audit(
                tenant_id, actor_id, action, entity_ref, occurred_at, details_json
            ) VALUES(?, ?, 'GATEWAY_LIMIT_POLICY_UPDATED', 'gateway-rate-limits', ?, ?)
            """,
            (
                tenant_id,
                actor_id.strip(),
                now,
                json.dumps(
                    {
                        "previous": (
                            {
                                "requests_per_minute": int(previous["requests_per_minute"]),
                                "daily_quota": int(previous["daily_quota"]),
                            }
                            if previous else None
                        ),
                        "configured": {
                            "requests_per_minute": requests_per_minute,
                            "daily_quota": daily_quota,
                        },
                        "platform_ceiling": {
                            "requests_per_minute": ceiling_minute,
                            "daily_quota": ceiling_daily,
                        },
                    },
                    sort_keys=True,
                ),
            ),
        )
        connection.commit()
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()
    return get_gateway_limit_policy(store, tenant_id)


def reserve_gateway_request(
    store: Any,
    *,
    connector_id: str,
    nonce: str,
    timestamp: int,
    body: bytes,
    requests_per_minute: int | None = None,
    daily_quota: int | None = None,
    now_epoch: int | None = None,
    key_version: int | None = None,
) -> dict[str, Any] | None:
    """Atomically reserve a fresh nonce and one bank-tenant-scoped quota unit.

    Returns remaining quota counters, or None for a reused nonce. Rejected
    over-limit attempts roll back without reserving the nonce or consuming quota.
    Only authenticated, validated signed events should call this function.
    """
    if not NONCE_PATTERN.fullmatch(nonce):
        raise ValueError("nonce format is invalid")
    configured_minute, configured_daily = gateway_request_limits()
    # Explicit limits are retained for deterministic tests and internal callers.
    # The live gateway uses the persisted tenant policy, clamped to these ceilings.
    minute_limit = requests_per_minute if requests_per_minute is not None else configured_minute
    day_limit = daily_quota if daily_quota is not None else configured_daily
    if type(minute_limit) is not int or not 1 <= minute_limit <= 1_000_000:
        raise ValueError("requests_per_minute must be an integer between 1 and 1000000")
    if type(day_limit) is not int or not 1 <= day_limit <= 1_000_000_000:
        raise ValueError("daily_quota must be an integer between 1 and 1000000000")

    # Preserve subsecond precision for connector-expiry enforcement. Quota
    # windows use integer epoch seconds, but the lease recheck must compare the
    # full timestamp so a request cannot reserve just after expiry within the
    # same second.
    if now_epoch is None:
        now = utc_now()
        epoch = int(now.timestamp())
    else:
        epoch = int(now_epoch)
        now = datetime.fromtimestamp(epoch, timezone.utc)
    minute_window = epoch // 60
    day_window = now.date().isoformat()
    minute_retry_after = 60 - (epoch % 60)
    next_day = datetime.combine(
        now.date() + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc
    )
    daily_retry_after = max(1, math.ceil(next_day.timestamp() - epoch))
    daily_reset_at = next_day.isoformat()

    ensure_gateway_schema(store)
    connection = store.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        active = connection.execute(
            """
            SELECT c.tenant_id, s.active_secret_version,
                   s.active_secret_fingerprint, s.next_secret_version,
                   s.next_secret_fingerprint, s.rotation_expires_at
            FROM enterprise_integration_connectors c
            JOIN enterprise_tenants t ON t.tenant_id=c.tenant_id
            LEFT JOIN enterprise_gateway_connector_security s
              ON s.connector_id=c.connector_id AND s.tenant_id=c.tenant_id
            WHERE c.connector_id=? AND c.status='active' AND t.status='active'
              AND (s.expires_at IS NULL OR s.expires_at>?)
            """,
            (connector_id, now.isoformat()),
        ).fetchone()
        if active is None:
            connection.rollback()
            raise ConnectorInactive("connector or tenant is no longer active")

        # Recheck the verified key version under the same write lock used to
        # reserve the nonce. This closes the race where rotation is finalized
        # after HMAC verification but before event acceptance.
        if key_version is not None:
            active_version = int(active["active_secret_version"] or 0)
            next_version = active["next_secret_version"]
            pending_is_open = bool(
                active["next_secret_fingerprint"]
                and active["rotation_expires_at"]
                and active["rotation_expires_at"] > now.isoformat()
            )
            accepted_version = (
                key_version == active_version
                and active_version >= 1
                and bool(active["active_secret_fingerprint"])
            ) or (
                key_version == next_version
                and pending_is_open
            ) or (
                key_version == 0
                and active_version < 1
                and not active["active_secret_fingerprint"]
            )
            if not accepted_version:
                connection.rollback()
                raise ConnectorInactive("connector key version is no longer active")

        tenant_id = str(active["tenant_id"])
        if requests_per_minute is None or daily_quota is None:
            policy = connection.execute(
                """
                SELECT requests_per_minute, daily_quota
                FROM enterprise_gateway_tenant_limits
                WHERE tenant_id=?
                """,
                (tenant_id,),
            ).fetchone()
            if policy is not None:
                if requests_per_minute is None:
                    minute_limit = min(int(policy["requests_per_minute"]), configured_minute)
                if daily_quota is None:
                    day_limit = min(int(policy["daily_quota"]), configured_daily)
        connection.execute(
            """
            DELETE FROM enterprise_gateway_usage
            WHERE period='minute' AND CAST(window_key AS INTEGER)<?
            """,
            (str(minute_window - 2),),
        )
        daily_retention = (now.date() - timedelta(days=35)).isoformat()
        connection.execute(
            "DELETE FROM enterprise_gateway_usage WHERE period='day' AND window_key<?",
            (daily_retention,),
        )

        minute_key = str(minute_window)
        minute_row = connection.execute(
            """
            SELECT request_count FROM enterprise_gateway_usage
            WHERE tenant_id=? AND period='minute' AND window_key=?
            """,
            (tenant_id, minute_key),
        ).fetchone()
        minute_count = int(minute_row["request_count"]) if minute_row else 0

        daily_row = connection.execute(
            """
            SELECT request_count FROM enterprise_gateway_usage
            WHERE tenant_id=? AND period='day' AND window_key=?
            """,
            (tenant_id, day_window),
        ).fetchone()
        daily_count = int(daily_row["request_count"]) if daily_row else 0

        if minute_count >= minute_limit:
            connection.rollback()
            raise GatewayRateLimitExceeded(
                scope="per_minute",
                limit=minute_limit,
                retry_after_seconds=minute_retry_after,
            )
        if daily_count >= day_limit:
            connection.rollback()
            raise GatewayRateLimitExceeded(
                scope="daily",
                limit=day_limit,
                retry_after_seconds=daily_retry_after,
                reset_at=daily_reset_at,
            )

        try:
            connection.execute(
                """
                INSERT INTO enterprise_gateway_nonces(
                    connector_id, nonce, signed_timestamp, body_sha256, received_at
                ) VALUES(?, ?, ?, ?, ?)
                """,
                (
                    connector_id, nonce, timestamp,
                    hashlib.sha256(body).hexdigest(), now.isoformat(),
                ),
            )
        except sqlite3.IntegrityError:
            connection.rollback()
            return None

        for period, window_key in (
            ("minute", minute_key),
            ("day", day_window),
        ):
            connection.execute(
                """
                INSERT INTO enterprise_gateway_usage(
                    tenant_id, period, window_key, request_count, updated_at
                ) VALUES(?, ?, ?, 1, ?)
                ON CONFLICT(tenant_id, period, window_key)
                DO UPDATE SET
                    request_count=enterprise_gateway_usage.request_count+1,
                    updated_at=excluded.updated_at
                """,
                (tenant_id, period, window_key, now.isoformat()),
            )
        connection.commit()
        return {
            "requests_per_minute": minute_limit,
            "remaining_per_minute": max(0, minute_limit - minute_count - 1),
            "daily_quota": day_limit,
            "remaining_daily": max(0, day_limit - daily_count - 1),
            "minute_reset_after_seconds": minute_retry_after,
            "daily_resets_at": daily_reset_at,
        }
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


def verify_request_signature_any(
    secrets_to_try: tuple[str, ...],
    supplied_signature: str,
    *,
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    body: bytes,
) -> bool:
    """Verify against all configured overlap keys without short-circuiting."""
    valid = False
    for secret in secrets_to_try:
        matched = verify_request_signature(
            secret,
            supplied_signature,
            method=method,
            path=path,
            timestamp=timestamp,
            nonce=nonce,
            body=body,
        )
        valid = bool(matched) | valid
    return valid
