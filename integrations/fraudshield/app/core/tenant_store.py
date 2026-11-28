from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import uuid4

from app.core.database import open_postgres_compat
from app.core.events import EventInput, bind_event_to_tenant
from app.core.tenancy import Permission, Role, TenantContext
from app.modules.network import NetworkGraphModule, extract_relationships, pseudonymous_node_id
from app.modules.phishing import canonical_domain
from app.modules.intelligence_sharing import (
    INTELLIGENCE_PATTERN_SEVERITY,
    IntelligenceEntityType,
    IntelligencePurpose,
    intelligence_reference_digest,
    validate_intelligence_pattern,
)


BASE = Path(__file__).resolve().parents[2]
DEFAULT_DB = BASE / "fraudstop.db"


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _key_hash(api_key: str) -> str:
    return hashlib.sha256(api_key.encode("utf-8")).hexdigest()


class IdempotencyConflict(ValueError):
    """An event ID was already used for a different payload in the same tenant."""


class InvalidAlertTransition(ValueError):
    """An alert status change is not allowed by the case workflow."""


class TenantDataStore:
    """Tenant credential and minimised event store.

    PostgreSQL is selected by the protected DATABASE_URL in managed deployments;
    SQLite remains available for isolated tests and development only.
    """

    def __init__(
        self,
        database_path: str | Path | None = None,
        *,
        intelligence_hmac_key: str | bytes | None = None,
    ) -> None:
        self.environment = os.getenv("FRAUDSHIELD_ENV", "development").strip().lower()
        if self.environment not in {"development", "staging", "production"}:
            raise RuntimeError("Invalid secure database environment configuration")
        configured_url = os.getenv("DATABASE_URL", "").strip() or None
        if self.environment == "production" and not configured_url:
            raise RuntimeError("Secure database configuration is required")
        # An explicit path is the isolated-test/developer override in non-production;
        # production always uses its protected PostgreSQL URL.
        self.database_url = (
            configured_url
            if self.environment == "production" or database_path is None
            else None
        )
        configured = database_path or os.getenv("FRAUDSTOP_DB") or DEFAULT_DB
        self.database_path = str(configured)
        self.intelligence_hmac_key = intelligence_hmac_key
        self._postgres_migrations_applied = False

    @property
    def is_postgres(self) -> bool:
        return self.database_url is not None

    def connect(self) -> Any:
        if self.is_postgres:
            parts = urlsplit(self.database_url)
            query = dict(parse_qsl(parts.query, keep_blank_values=True))
            try:
                requested_timeout = int(query.get("connect_timeout", "5"))
            except (TypeError, ValueError):
                requested_timeout = 5
            query["connect_timeout"] = str(max(1, min(requested_timeout, 5)))
            bounded_url = urlunsplit(parts._replace(query=urlencode(query)))
            try:
                return open_postgres_compat(bounded_url)
            except Exception:
                raise RuntimeError("PostgreSQL connection failed") from None
        if self.database_path != ":memory:":
            Path(self.database_path).expanduser().resolve().parent.mkdir(
                parents=True, exist_ok=True
            )
        try:
            busy_timeout_ms = int(os.getenv("FRAUDSHIELD_SQLITE_BUSY_TIMEOUT_MS", "150"))
        except (TypeError, ValueError):
            busy_timeout_ms = 150
        # Bound the request-path lock wait while allowing the full configured window.
        busy_timeout_ms = max(5, min(busy_timeout_ms, 150))
        connection = sqlite3.connect(
            self.database_path, timeout=busy_timeout_ms / 1000
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute(f"PRAGMA busy_timeout={busy_timeout_ms}")
        return connection

    def initialize(self) -> None:
        if self.is_postgres:
            if not self._postgres_migrations_applied:
                try:
                    from scripts.migrate_postgres import apply_migrations
                    apply_migrations(self.database_url)
                except Exception:
                    raise RuntimeError("PostgreSQL schema initialization failed") from None
                self._postgres_migrations_applied = True
            return
        connection = self.connect()
        try:
            if self.database_path != ":memory:":
                journal_mode = connection.execute("PRAGMA journal_mode=WAL").fetchone()
                if journal_mode is None or str(journal_mode[0]).lower() != "wal":
                    raise sqlite3.OperationalError("SQLite WAL mode could not be enabled")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS enterprise_tenants (
                    tenant_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active'
                        CHECK(status IN ('active', 'suspended')),
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS enterprise_api_credentials (
                    credential_id TEXT PRIMARY KEY,
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    actor_id TEXT NOT NULL,
                    role TEXT NOT NULL CHECK(role IN (
                        'platform_admin', 'tenant_admin', 'analyst', 'auditor', 'evaluator'
                    )),
                    key_hash TEXT NOT NULL UNIQUE,
                    environment TEXT NOT NULL DEFAULT 'development'
                        CHECK(environment IN ('development', 'staging', 'production')),
                    label TEXT NOT NULL,
                    permission_overrides_json TEXT NOT NULL DEFAULT '[]',
                    source_system TEXT,
                    allowed_event_types_json TEXT NOT NULL DEFAULT '[]',
                    status TEXT NOT NULL DEFAULT 'active'
                        CHECK(status IN ('active', 'revoked')),
                    created_at TEXT NOT NULL,
                    expires_at TEXT,
                    revoked_at TEXT,
                    last_used_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_enterprise_credentials_tenant
                    ON enterprise_api_credentials(tenant_id, status);

                CREATE TABLE IF NOT EXISTS enterprise_events (
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    event_id TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    received_at TEXT NOT NULL,
                    source TEXT NOT NULL,
                    subject_ref TEXT,
                    correlation_id TEXT,
                    attributes_json TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    PRIMARY KEY (tenant_id, event_id)
                );

                CREATE INDEX IF NOT EXISTS idx_enterprise_events_tenant_time
                    ON enterprise_events(tenant_id, occurred_at DESC);

                CREATE TABLE IF NOT EXISTS enterprise_graph_nodes (
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    node_id TEXT NOT NULL,
                    node_type TEXT NOT NULL,
                    first_seen TEXT NOT NULL,
                    last_seen TEXT NOT NULL,
                    PRIMARY KEY(tenant_id, node_id)
                );

                CREATE INDEX IF NOT EXISTS idx_graph_nodes_tenant_type
                    ON enterprise_graph_nodes(tenant_id, node_type);

                CREATE TABLE IF NOT EXISTS enterprise_graph_edges (
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    edge_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    source_node_id TEXT NOT NULL,
                    source_type TEXT NOT NULL,
                    target_node_id TEXT NOT NULL,
                    target_type TEXT NOT NULL,
                    relationship_type TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    amount_minor INTEGER,
                    currency TEXT,
                    PRIMARY KEY(tenant_id, edge_id),
                    UNIQUE(tenant_id, event_id, source_node_id, target_node_id, relationship_type),
                    FOREIGN KEY(tenant_id, event_id)
                        REFERENCES enterprise_events(tenant_id, event_id)
                );

                CREATE INDEX IF NOT EXISTS idx_graph_edges_tenant_source_time
                    ON enterprise_graph_edges(tenant_id, source_node_id, occurred_at DESC);

                CREATE INDEX IF NOT EXISTS idx_graph_edges_tenant_target_time
                    ON enterprise_graph_edges(tenant_id, target_node_id, occurred_at DESC);

                CREATE TABLE IF NOT EXISTS enterprise_tenant_modules (
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    module_key TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),
                    enabled_at TEXT NOT NULL,
                    PRIMARY KEY(tenant_id, module_key)
                );

                CREATE TABLE IF NOT EXISTS enterprise_assessments (
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    assessment_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    module_key TEXT NOT NULL,
                    detector_version TEXT NOT NULL,
                    priority_score INTEGER NOT NULL CHECK(priority_score BETWEEN 0 AND 100),
                    severity TEXT NOT NULL,
                    findings_json TEXT NOT NULL,
                    explanation TEXT NOT NULL,
                    needs_human_review INTEGER NOT NULL CHECK(needs_human_review IN (0, 1)),
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(tenant_id, assessment_id),
                    UNIQUE(tenant_id, event_id, module_key),
                    FOREIGN KEY(tenant_id, event_id)
                        REFERENCES enterprise_events(tenant_id, event_id)
                );

                CREATE TABLE IF NOT EXISTS enterprise_alerts (
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    alert_id TEXT NOT NULL,
                    assessment_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'new'
                        CHECK(status IN ('new', 'triaged', 'investigating', 'resolved')),
                    created_at TEXT NOT NULL,
                    review_label TEXT,
                    review_note TEXT,
                    reviewed_by TEXT,
                    reviewed_at TEXT,
                    PRIMARY KEY(tenant_id, alert_id),
                    UNIQUE(tenant_id, assessment_id),
                    FOREIGN KEY(tenant_id, assessment_id)
                        REFERENCES enterprise_assessments(tenant_id, assessment_id)
                );

                CREATE INDEX IF NOT EXISTS idx_enterprise_alerts_tenant_status
                    ON enterprise_alerts(tenant_id, status, created_at DESC);

                CREATE TABLE IF NOT EXISTS enterprise_case_notes (
                    tenant_id TEXT NOT NULL,
                    note_id TEXT NOT NULL,
                    alert_id TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    note_text TEXT NOT NULL CHECK(length(note_text) <= 2000),
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(tenant_id, note_id),
                    FOREIGN KEY(tenant_id, alert_id)
                        REFERENCES enterprise_alerts(tenant_id, alert_id)
                );

                CREATE INDEX IF NOT EXISTS idx_case_notes_alert_time
                    ON enterprise_case_notes(tenant_id, alert_id, created_at);

                CREATE TABLE IF NOT EXISTS enterprise_alert_status_history (
                    tenant_id TEXT NOT NULL,
                    history_id TEXT NOT NULL,
                    alert_id TEXT NOT NULL,
                    from_status TEXT,
                    to_status TEXT NOT NULL
                        CHECK(to_status IN ('new', 'triaged', 'investigating', 'resolved')),
                    actor_id TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(tenant_id, history_id),
                    FOREIGN KEY(tenant_id, alert_id)
                        REFERENCES enterprise_alerts(tenant_id, alert_id)
                );

                CREATE INDEX IF NOT EXISTS idx_alert_status_history_alert_time
                    ON enterprise_alert_status_history(tenant_id, alert_id, created_at);

                CREATE TABLE IF NOT EXISTS enterprise_intelligence_consortia (
                    consortium_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'active'
                        CHECK(status IN ('active', 'suspended')),
                    policy_version TEXT NOT NULL,
                    minimum_independent_sources INTEGER NOT NULL DEFAULT 2
                        CHECK(minimum_independent_sources BETWEEN 2 AND 5),
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS enterprise_intelligence_memberships (
                    consortium_id TEXT NOT NULL
                        REFERENCES enterprise_intelligence_consortia(consortium_id),
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending', 'active', 'suspended', 'revoked')),
                    agreement_version TEXT NOT NULL,
                    requested_by TEXT NOT NULL,
                    requested_at TEXT NOT NULL,
                    approved_by TEXT,
                    approved_at TEXT,
                    revoked_by TEXT,
                    revoked_at TEXT,
                    PRIMARY KEY(consortium_id, tenant_id)
                );

                CREATE INDEX IF NOT EXISTS idx_intel_membership_tenant_status
                    ON enterprise_intelligence_memberships(tenant_id, status);

                CREATE TABLE IF NOT EXISTS enterprise_shared_intelligence (
                    indicator_id TEXT PRIMARY KEY,
                    consortium_id TEXT NOT NULL
                        REFERENCES enterprise_intelligence_consortia(consortium_id),
                    contributor_tenant_id TEXT NOT NULL
                        REFERENCES enterprise_tenants(tenant_id),
                    entity_type TEXT NOT NULL
                        CHECK(entity_type IN ('account', 'beneficiary', 'device', 'wallet', 'merchant', 'agent')),
                    reference_digest TEXT NOT NULL,
                    pattern_code TEXT NOT NULL,
                    source_alert_id TEXT NOT NULL,
                    agreement_version TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending', 'active', 'revoked', 'expired')),
                    proposed_by TEXT NOT NULL,
                    proposed_at TEXT NOT NULL,
                    approved_by TEXT,
                    approved_at TEXT,
                    expires_at TEXT NOT NULL,
                    revoked_by TEXT,
                    revoked_at TEXT,
                    revoke_reason_code TEXT,
                    UNIQUE(consortium_id, contributor_tenant_id, entity_type, reference_digest, pattern_code, source_alert_id)
                );

                CREATE INDEX IF NOT EXISTS idx_shared_intel_lookup
                    ON enterprise_shared_intelligence(
                        consortium_id, entity_type, reference_digest, status, expires_at
                    );

                CREATE INDEX IF NOT EXISTS idx_shared_intel_contributor
                    ON enterprise_shared_intelligence(contributor_tenant_id, status, proposed_at DESC);

                CREATE TABLE IF NOT EXISTS enterprise_phishing_protected_domains (
                    tenant_id TEXT NOT NULL REFERENCES enterprise_tenants(tenant_id),
                    domain TEXT NOT NULL,
                    created_by TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(tenant_id, domain)
                );

                CREATE INDEX IF NOT EXISTS idx_phishing_domains_tenant
                    ON enterprise_phishing_protected_domains(tenant_id, domain);

                CREATE TABLE IF NOT EXISTS enterprise_tenant_audit (
                    audit_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    tenant_id TEXT NOT NULL,
                    actor_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    entity_ref TEXT NOT NULL,
                    occurred_at TEXT NOT NULL,
                    details_json TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_enterprise_audit_tenant_time
                    ON enterprise_tenant_audit(tenant_id, occurred_at DESC);
                """
            )
            # Additive upgrades keep credentials already issued to bank tenants working.
            credential_columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(enterprise_api_credentials)"
                ).fetchall()
            }
            if "permission_overrides_json" not in credential_columns:
                connection.execute(
                    "ALTER TABLE enterprise_api_credentials "
                    "ADD COLUMN permission_overrides_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "source_system" not in credential_columns:
                connection.execute(
                    "ALTER TABLE enterprise_api_credentials ADD COLUMN source_system TEXT"
                )
            if "allowed_event_types_json" not in credential_columns:
                connection.execute(
                    "ALTER TABLE enterprise_api_credentials "
                    "ADD COLUMN allowed_event_types_json TEXT NOT NULL DEFAULT '[]'"
                )
            if "environment" not in credential_columns:
                connection.execute(
                    "ALTER TABLE enterprise_api_credentials ADD COLUMN environment TEXT NOT NULL DEFAULT 'development' "
                    "CHECK(environment IN ('development', 'staging', 'production'))"
                )
            connection.commit()
        finally:
            connection.close()

    def create_tenant(self, tenant_id: str, display_name: str) -> None:
        if not tenant_id.strip() or not display_name.strip():
            raise ValueError("tenant_id and display_name are required")
        connection = self.connect()
        try:
            connection.execute(
                """
                INSERT INTO enterprise_tenants(tenant_id, display_name, status, created_at)
                VALUES(?, ?, 'active', ?)
                ON CONFLICT(tenant_id) DO NOTHING
                """,
                (tenant_id.strip(), display_name.strip(), _utc_now()),
            )
            existing = connection.execute(
                "SELECT display_name FROM enterprise_tenants WHERE tenant_id=?",
                (tenant_id.strip(),),
            ).fetchone()
            if existing is None or existing["display_name"] != display_name.strip():
                raise ValueError("tenant_id already exists with a different display name")
            connection.execute(
                """
                INSERT INTO enterprise_tenant_modules(tenant_id, module_key, enabled, enabled_at)
                VALUES(?, 'banking', 1, ?)
                ON CONFLICT(tenant_id, module_key) DO NOTHING
                """,
                (tenant_id.strip(), _utc_now()),
            )
            connection.execute(
                """
                INSERT INTO enterprise_tenant_modules(tenant_id, module_key, enabled, enabled_at)
                VALUES(?, 'network', 1, ?)
                ON CONFLICT(tenant_id, module_key) DO NOTHING
                """,
                (tenant_id.strip(), _utc_now()),
            )
            connection.execute(
                """
                INSERT INTO enterprise_tenant_modules(tenant_id, module_key, enabled, enabled_at)
                VALUES(?, 'telecom', 1, ?)
                ON CONFLICT(tenant_id, module_key) DO NOTHING
                """,
                (tenant_id.strip(), _utc_now()),
            )
            connection.execute(
                """
                INSERT INTO enterprise_tenant_modules(tenant_id, module_key, enabled, enabled_at)
                VALUES(?, 'phishing', 1, ?)
                ON CONFLICT(tenant_id, module_key) DO NOTHING
                """,
                (tenant_id.strip(), _utc_now()),
            )
            connection.execute(
                """
                INSERT INTO enterprise_tenant_modules(tenant_id, module_key, enabled, enabled_at)
                VALUES(?, 'enterprise', 1, ?)
                ON CONFLICT(tenant_id, module_key) DO NOTHING
                """,
                (tenant_id.strip(), _utc_now()),
            )
            connection.commit()
        finally:
            connection.close()

    def add_phishing_protected_domain(
        self, *, tenant_id: str, domain: str, actor_id: str
    ) -> dict[str, Any]:
        clean_domain = canonical_domain(domain)
        now = _utc_now()
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            tenant = connection.execute(
                "SELECT status FROM enterprise_tenants WHERE tenant_id=?", (tenant_id,)
            ).fetchone()
            if tenant is None or tenant["status"] != "active":
                raise ValueError("active tenant not found")
            connection.execute(
                """
                INSERT INTO enterprise_phishing_protected_domains(
                    tenant_id, domain, created_by, created_at
                ) VALUES(?, ?, ?, ?)
                ON CONFLICT(tenant_id, domain) DO NOTHING
                """,
                (tenant_id, clean_domain, actor_id, now),
            )
            connection.execute(
                """
                INSERT INTO enterprise_tenant_audit(
                    tenant_id, actor_id, action, entity_ref, occurred_at, details_json
                ) VALUES(?, ?, 'PHISHING_PROTECTED_DOMAIN_ADDED', ?, ?, '{}')
                """,
                (tenant_id, actor_id, clean_domain, now),
            )
            connection.commit()
            return {"domain": clean_domain, "tenant_id": tenant_id, "created_at": now}
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def list_phishing_protected_domains(self, tenant_id: str) -> list[dict[str, Any]]:
        connection = self.connect()
        try:
            rows = connection.execute(
                """
                SELECT domain, created_by, created_at
                FROM enterprise_phishing_protected_domains
                WHERE tenant_id=? ORDER BY domain
                """,
                (tenant_id,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            connection.close()

    def remove_phishing_protected_domain(
        self, *, tenant_id: str, domain: str, actor_id: str
    ) -> bool:
        clean_domain = canonical_domain(domain)
        now = _utc_now()
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            deleted = connection.execute(
                "DELETE FROM enterprise_phishing_protected_domains WHERE tenant_id=? AND domain=?",
                (tenant_id, clean_domain),
            ).rowcount
            if deleted:
                connection.execute(
                    """
                    INSERT INTO enterprise_tenant_audit(
                        tenant_id, actor_id, action, entity_ref, occurred_at, details_json
                    ) VALUES(?, ?, 'PHISHING_PROTECTED_DOMAIN_REMOVED', ?, ?, '{}')
                    """,
                    (tenant_id, actor_id, clean_domain, now),
                )
            connection.commit()
            return bool(deleted)
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def issue_credential(
        self,
        *,
        tenant_id: str,
        actor_id: str,
        role: Role,
        label: str,
        expires_at: str | None = None,
        environment: str | None = None,
    ) -> str:
        environment = environment or self.environment
        if environment not in {"development", "staging", "production"}:
            raise ValueError("environment must be development, staging, or production")
        if not actor_id.strip() or not label.strip():
            raise ValueError("actor_id and label are required")
        if not isinstance(role, Role):
            raise ValueError("role must be a valid Role")
        now = datetime.now(timezone.utc)
        if expires_at is None:
            expires_at = (now + timedelta(days=30)).isoformat()
        else:
            try:
                expiry = datetime.fromisoformat(expires_at.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError("expires_at must be an ISO-8601 timestamp") from exc
            if expiry.tzinfo is None or expiry <= now:
                raise ValueError("expires_at must include a timezone and be in the future")
            expires_at = expiry.astimezone(timezone.utc).isoformat()

        api_key = "fs_eval_" + secrets.token_urlsafe(32)
        connection = self.connect()
        try:
            tenant = connection.execute(
                "SELECT status FROM enterprise_tenants WHERE tenant_id=?",
                (tenant_id,),
            ).fetchone()
            if tenant is None or tenant["status"] != "active":
                raise ValueError("active tenant must exist before issuing a credential")
            credential_id = str(uuid4())
            connection.execute(
                """
                INSERT INTO enterprise_api_credentials(
                    credential_id, tenant_id, actor_id, role, key_hash, environment, label,
                    status, created_at, expires_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (
                    credential_id, tenant_id, actor_id.strip(), role.value,
                    _key_hash(api_key), environment, label.strip(), _utc_now(), expires_at,
                ),
            )
            connection.execute(
                """
                INSERT INTO enterprise_tenant_audit(
                    tenant_id, actor_id, action, entity_ref, occurred_at, details_json
                ) VALUES(?, ?, 'CREDENTIAL_ISSUED', ?, ?, ?)
                """,
                (
                    tenant_id, actor_id.strip(), credential_id, _utc_now(),
                    json.dumps({"role": role.value, "label": label.strip(), "expires_at": expires_at}),
                ),
            )
            connection.commit()
        finally:
            connection.close()
        return api_key

    def issue_adapter_credential(
        self,
        *,
        tenant_id: str,
        actor_id: str,
        label: str,
        source_system: str,
        validity_days: int = 90,
    ) -> str:
        """Issue a one-time bank adapter key restricted to event ingestion."""
        if not actor_id.strip() or len(actor_id) > 128:
            raise ValueError("actor_id is required and must be at most 128 characters")
        if not label.strip() or len(label) > 120:
            raise ValueError("label is required and must be at most 120 characters")
        if not re.fullmatch(r"[a-z][a-z0-9._:-]{1,79}", source_system):
            raise ValueError("source_system must be a lowercase bank adapter identifier")
        if type(validity_days) is not int or not 1 <= validity_days <= 365:
            raise ValueError("validity_days must be an integer between 1 and 365")

        issued_at = datetime.now(timezone.utc)
        created_at = issued_at.isoformat()
        expires_at = (issued_at + timedelta(days=validity_days)).isoformat()
        api_key = "fs_adapter_" + secrets.token_urlsafe(32)
        permissions = (Permission.EVENT_INGEST, Permission.EVENT_ANALYSE)
        permission_json = json.dumps(sorted(permission.value for permission in permissions))

        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            tenant = connection.execute(
                "SELECT status FROM enterprise_tenants WHERE tenant_id=?",
                (tenant_id,),
            ).fetchone()
            if tenant is None or tenant["status"] != "active":
                raise ValueError("active tenant must exist before issuing an adapter credential")
            existing = connection.execute(
                """
                SELECT 1 FROM enterprise_api_credentials
                WHERE tenant_id=? AND source_system=? AND status='active'
                  AND expires_at>?
                LIMIT 1
                """,
                (tenant_id, source_system, created_at),
            ).fetchone()
            if existing is not None:
                raise ValueError(
                    "An active adapter key already exists for this source. Revoke it before generating a replacement."
                )

            credential_id = str(uuid4())
            connection.execute(
                """
                INSERT INTO enterprise_api_credentials(
                    credential_id, tenant_id, actor_id, role, key_hash, environment, label,
                    permission_overrides_json, source_system, allowed_event_types_json,
                    status, created_at, expires_at
                ) VALUES(?, ?, ?, 'analyst', ?, ?, ?, ?, ?, ?, 'active', ?, ?)
                """,
                (
                    credential_id,
                    tenant_id,
                    actor_id.strip(),
                    _key_hash(api_key),
                    self.environment,
                    label.strip(),
                    permission_json,
                    source_system,
                    json.dumps(["banking.transaction", "banking.account_activity"]),
                    created_at,
                    expires_at,
                ),
            )
            connection.execute(
                """
                INSERT INTO enterprise_tenant_audit(
                    tenant_id, actor_id, action, entity_ref, occurred_at, details_json
                ) VALUES(?, ?, 'BANK_ADAPTER_CREDENTIAL_ISSUED', ?, ?, ?)
                """,
                (
                    tenant_id,
                    actor_id.strip(),
                    credential_id,
                    created_at,
                    json.dumps({
                        "label": label.strip(),
                        "source_system": source_system,
                        "permissions": [permission.value for permission in permissions],
                        "expires_at": expires_at,
                        "credential_prefix": "fs_adapter_",
                        "secret_storage": "sha256_hash_only",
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
        return api_key

    def credential_id_for_api_key(self, api_key: str) -> str | None:
        connection = self.connect()
        try:
            row = connection.execute(
                "SELECT credential_id FROM enterprise_api_credentials WHERE key_hash=?",
                (_key_hash(api_key),),
            ).fetchone()
            return row["credential_id"] if row else None
        finally:
            connection.close()

    def revoke_credential(self, credential_id: str) -> bool:
        connection = self.connect()
        try:
            row = connection.execute(
                """
                SELECT tenant_id, actor_id FROM enterprise_api_credentials
                WHERE credential_id=? AND status='active'
                """,
                (credential_id,),
            ).fetchone()
            if row is None:
                return False
            now = _utc_now()
            connection.execute(
                """
                UPDATE enterprise_api_credentials
                SET status='revoked', revoked_at=?
                WHERE credential_id=? AND status='active'
                """,
                (now, credential_id),
            )
            connection.execute(
                """
                INSERT INTO enterprise_tenant_audit(
                    tenant_id, actor_id, action, entity_ref, occurred_at, details_json
                ) VALUES(?, ?, 'CREDENTIAL_REVOKED', ?, ?, '{}')
                """,
                (row["tenant_id"], row["actor_id"], credential_id, now),
            )
            connection.commit()
            return True
        finally:
            connection.close()

    def authenticate(self, api_key: str) -> TenantContext | None:
        recognised_prefix = api_key.startswith(("fs_eval_", "fs_adapter_"))
        if not recognised_prefix or len(api_key) > 160:
            return None
        connection = self.connect()
        try:
            row = connection.execute(
                """
                SELECT c.tenant_id, c.actor_id, c.role, c.status AS credential_status,
                       c.expires_at, c.permission_overrides_json, c.source_system,
                       c.allowed_event_types_json, t.status AS tenant_status
                FROM enterprise_api_credentials c
                JOIN enterprise_tenants t ON t.tenant_id = c.tenant_id
                WHERE c.key_hash=? AND c.environment=?
                """,
                (_key_hash(api_key), self.environment),
            ).fetchone()
            if row is None or row["credential_status"] != "active":
                return None
            if row["tenant_status"] != "active":
                return None
            if row["expires_at"]:
                try:
                    expiry = datetime.fromisoformat(row["expires_at"])
                    if expiry.tzinfo is None or expiry <= datetime.now(timezone.utc):
                        return None
                except ValueError:
                    return None
            connection.execute(
                """
                UPDATE enterprise_api_credentials SET last_used_at=?
                WHERE key_hash=? AND status='active'
                """,
                (_utc_now(), _key_hash(api_key)),
            )
            connection.commit()
            try:
                stored_permissions = json.loads(row["permission_overrides_json"] or "[]")
                if not isinstance(stored_permissions, list):
                    return None
                permission_overrides = (
                    frozenset(Permission(value) for value in stored_permissions)
                    if stored_permissions else None
                )
            except (TypeError, ValueError):
                return None

            source_system = row["source_system"]
            try:
                stored_event_types = json.loads(row["allowed_event_types_json"] or "[]")
                if not isinstance(stored_event_types, list):
                    return None
                allowed_event_types = (
                    frozenset(stored_event_types) if stored_event_types else None
                )
            except (TypeError, ValueError):
                return None
            if api_key.startswith("fs_adapter_"):
                if (
                    permission_overrides != frozenset({Permission.EVENT_INGEST, Permission.EVENT_ANALYSE})
                    or not source_system
                    or allowed_event_types != frozenset({
                        "banking.transaction", "banking.account_activity"
                    })
                ):
                    return None
            return TenantContext(
                tenant_id=row["tenant_id"],
                actor_id=row["actor_id"],
                roles=frozenset({Role(row["role"])}),
                auth_method="tenant-scoped-api-key",
                permission_overrides=permission_overrides,
                source_system=source_system,
                allowed_event_types=allowed_event_types,
            )
        finally:
            connection.close()

    def enabled_modules(self, tenant_id: str) -> frozenset[str]:
        connection = self.connect()
        try:
            rows = connection.execute(
                """
                SELECT module_key FROM enterprise_tenant_modules
                WHERE tenant_id=? AND enabled=1
                """,
                (tenant_id,),
            ).fetchall()
            return frozenset(row["module_key"] for row in rows)
        finally:
            connection.close()

    @staticmethod
    def _insert_detection(
        connection: sqlite3.Connection,
        *,
        tenant_id: str,
        event_id: str,
        detection: Any,
        created_at: str,
        actor_id: str,
    ) -> None:
        payload = detection.model_dump(mode="json")
        assessment_id = str(uuid4())
        connection.execute(
            """
            INSERT INTO enterprise_assessments(
                tenant_id, assessment_id, event_id, module_key, detector_version,
                priority_score, severity, findings_json, explanation,
                needs_human_review, created_at
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                tenant_id, assessment_id, event_id, payload["module"],
                payload["detector_version"], payload["priority_score"], payload["severity"],
                json.dumps(payload["findings"], sort_keys=True), payload["explanation"],
                1 if payload["needs_human_review"] else 0, created_at,
            ),
        )
        if payload["findings"]:
            alert_id = str(uuid4())
            connection.execute(
                """
                INSERT INTO enterprise_alerts(
                    tenant_id, alert_id, assessment_id, event_id, status, created_at
                ) VALUES(?, ?, ?, ?, 'new', ?)
                """,
                (tenant_id, alert_id, assessment_id, event_id, created_at),
            )
            connection.execute(
                """
                INSERT INTO enterprise_alert_status_history(
                    tenant_id, history_id, alert_id, from_status, to_status,
                    actor_id, reason, created_at
                ) VALUES(?, ?, ?, NULL, 'new', ?, 'alert_created', ?)
                """,
                (tenant_id, str(uuid4()), alert_id, actor_id, created_at),
            )

    @staticmethod
    def _record_gateway_ingestion_in_transaction(
        connection: sqlite3.Connection,
        *,
        tenant_id: str,
        connector_id: str,
        event_id: str,
        event_type: str,
        duplicate: bool,
        key_version: int | None,
        occurred_at: str,
        update_last_seen: bool = True,
    ) -> None:
        """Write connector activity and its audit record in the event transaction."""
        if update_last_seen:
            connection.execute(
                """
                UPDATE enterprise_integration_connectors
                SET last_seen_at=?
                WHERE tenant_id=? AND connector_id=? AND status='active'
                """,
                (occurred_at, tenant_id, connector_id),
            )
        connection.execute(
            """
            INSERT INTO enterprise_tenant_audit(
                tenant_id, actor_id, action, entity_ref, occurred_at, details_json
            ) VALUES(?, ?, 'GATEWAY_EVENT_ACCEPTED', ?, ?, ?)
            """,
            (
                tenant_id, f"connector:{connector_id}", event_id, occurred_at,
                json.dumps({
                    "connector_id": connector_id,
                    "event_type": event_type,
                    "duplicate": duplicate,
                    "key_version": key_version,
                }, sort_keys=True),
            ),
        )

    def ingest_event(
        self,
        context: TenantContext,
        event: EventInput,
        detection: Any | None = None,
        additional_detections: tuple[Any, ...] = (),
        *,
        defer_network_analysis: bool = False,
        gateway_connector_id: str | None = None,
        gateway_key_version: int | None = None,
    ) -> tuple[bool, str]:
        payload = event.model_dump(mode="json")
        canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        payload_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        received_at = _utc_now()
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            tenant = connection.execute(
                "SELECT status FROM enterprise_tenants WHERE tenant_id=?",
                (context.tenant_id,),
            ).fetchone()
            if tenant is None or tenant["status"] != "active":
                raise PermissionError("tenant is not active")
            existing = connection.execute(
                """
                SELECT payload_hash FROM enterprise_events
                WHERE tenant_id=? AND event_id=?
                """,
                (context.tenant_id, str(event.event_id)),
            ).fetchone()
            if existing:
                if existing["payload_hash"] == payload_hash:
                    if gateway_connector_id is not None:
                        self._record_gateway_ingestion_in_transaction(
                            connection,
                            tenant_id=context.tenant_id,
                            connector_id=gateway_connector_id,
                            event_id=str(event.event_id),
                            event_type=event.event_type.value,
                            duplicate=True,
                            key_version=gateway_key_version,
                            occurred_at=received_at,
                        )
                        connection.commit()
                    else:
                        connection.rollback()
                    return True, str(event.event_id)
                connection.rollback()
                raise IdempotencyConflict(
                    "event_id has already been used for a different payload"
                )
            connection.execute(
                """
                INSERT INTO enterprise_events(
                    tenant_id, event_id, event_type, occurred_at, received_at,
                    source, subject_ref, correlation_id, attributes_json, payload_hash
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    context.tenant_id, str(event.event_id), event.event_type.value,
                    event.occurred_at.isoformat(), received_at, event.source,
                    event.subject_ref,
                    str(event.correlation_id) if event.correlation_id else None,
                    json.dumps(event.attributes, sort_keys=True, separators=(",", ":")),
                    payload_hash,
                ),
            )
            detections = ((detection,) if detection is not None else ()) + tuple(additional_detections)
            for assessment in detections:
                self._insert_detection(
                    connection,
                    tenant_id=context.tenant_id,
                    event_id=str(event.event_id),
                    detection=assessment,
                    created_at=received_at,
                    actor_id=context.actor_id,
                )

            if defer_network_analysis:
                # Atomically persist the accepted event and its background job.
                connection.execute(
                    """
                    INSERT INTO enterprise_network_outbox(
                        tenant_id, event_id, status, attempts, created_at, updated_at
                    ) VALUES(?, ?, 'pending', 0, ?, ?)
                    ON CONFLICT(tenant_id, event_id) DO NOTHING
                    """,
                    (context.tenant_id, str(event.event_id), received_at, received_at),
                )

            network_enabled = connection.execute(
                """
                SELECT 1 FROM enterprise_tenant_modules
                WHERE tenant_id=? AND module_key='network' AND enabled=1
                """,
                (context.tenant_id,),
            ).fetchone() is not None
            graph_edge_count = 0
            network_analysis_performed = False
            if network_enabled and not defer_network_analysis:
                bound_event = bind_event_to_tenant(event, context=context)
                relationships = extract_relationships(bound_event)
                amount_minor = (
                    event.attributes.get("amount_minor")
                    if type(event.attributes.get("amount_minor")) is int
                    and event.attributes.get("amount_minor") >= 0
                    else None
                )
                currency = event.attributes.get("currency")
                if not isinstance(currency, str) or len(currency) != 3 or not currency.isalpha():
                    currency = None
                for relationship in relationships:
                    for node_id, node_type in (
                        (relationship.source_node_id, relationship.source_type),
                        (relationship.target_node_id, relationship.target_type),
                    ):
                        connection.execute(
                            """
                            INSERT INTO enterprise_graph_nodes(
                                tenant_id, node_id, node_type, first_seen, last_seen
                            ) VALUES(?, ?, ?, ?, ?)
                            ON CONFLICT(tenant_id, node_id) DO UPDATE SET
                                first_seen=MIN(first_seen, excluded.first_seen),
                                last_seen=MAX(last_seen, excluded.last_seen)
                            """,
                            (
                                context.tenant_id, node_id, node_type,
                                event.occurred_at.isoformat(), event.occurred_at.isoformat(),
                            ),
                        )
                    connection.execute(
                        """
                        INSERT INTO enterprise_graph_edges(
                            tenant_id, edge_id, event_id, source_node_id, source_type,
                            target_node_id, target_type, relationship_type, occurred_at,
                            amount_minor, currency
                        ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(tenant_id, event_id, source_node_id, target_node_id, relationship_type)
                        DO NOTHING
                        """,
                        (
                            context.tenant_id, str(uuid4()), str(event.event_id),
                            relationship.source_node_id, relationship.source_type,
                            relationship.target_node_id, relationship.target_type,
                            relationship.relationship_type, event.occurred_at.isoformat(),
                            amount_minor if relationship.relationship_type == "TRANSFER_TO" else None,
                            currency if relationship.relationship_type == "TRANSFER_TO" else None,
                        ),
                    )
                    graph_edge_count += 1

                if relationships:
                    window_start = (
                        event.occurred_at.astimezone(timezone.utc) - timedelta(days=30)
                    ).isoformat()
                    rows = connection.execute(
                        """
                        SELECT event_id, source_node_id, source_type, target_node_id,
                               target_type, relationship_type, occurred_at,
                               amount_minor, currency
                        FROM enterprise_graph_edges
                        WHERE tenant_id=? AND occurred_at>=?
                        ORDER BY occurred_at DESC
                        LIMIT 10000
                        """,
                        (context.tenant_id, window_start),
                    ).fetchall()
                    network_result = NetworkGraphModule().analyse(
                        bound_event,
                        [dict(row) for row in rows],
                        context=context,
                    )
                    self._insert_detection(
                        connection,
                        tenant_id=context.tenant_id,
                        event_id=str(event.event_id),
                        detection=network_result,
                        created_at=received_at,
                        actor_id=context.actor_id,
                    )
                    network_analysis_performed = True

            connection.execute(
                """
                INSERT INTO enterprise_tenant_audit(
                    tenant_id, actor_id, action, entity_ref, occurred_at, details_json
                ) VALUES(?, ?, 'EVENT_INGESTED', ?, ?, ?)
                """,
                (
                    context.tenant_id, context.actor_id, str(event.event_id),
                    received_at,
                    json.dumps(
                        {
                            "event_type": event.event_type.value,
                            "source": event.source,
                            "analysis_performed": detection is not None or bool(additional_detections),
                            "assessment_modules": [
                                item.module.value for item in detections
                            ],
                            "network_analysis_performed": network_analysis_performed,
                            "graph_edges_added": graph_edge_count,
                        },
                        sort_keys=True,
                    ),
                ),
            )
            if gateway_connector_id is not None:
                self._record_gateway_ingestion_in_transaction(
                    connection,
                    tenant_id=context.tenant_id,
                    connector_id=gateway_connector_id,
                    event_id=str(event.event_id),
                    event_type=event.event_type.value,
                    duplicate=False,
                    key_version=gateway_key_version,
                    occurred_at=received_at,
                )
            connection.commit()
            return False, str(event.event_id)
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()


    def ingest_events_batch(
        self,
        context: TenantContext,
        records: list[tuple[EventInput, Any | None]],
        *,
        gateway_connector_id: str,
        gateway_key_version: int | None,
        defer_network_analysis: bool = True,
        max_batch_size: int = 25,
    ) -> list[dict[str, Any]]:
        """Persist a bounded set of bank events, assessments, outbox jobs and audit rows in one commit.

        A batch is atomic: a payload conflict or storage error rolls back the
        entire batch. Event-ID idempotency is still evaluated independently
        for each event, so retrying the exact batch with a fresh signed nonce
        returns duplicate statuses without creating extra event rows.
        """
        if not records or len(records) > max_batch_size:
            raise ValueError(f"batch must contain between 1 and {max_batch_size} events")
        if not gateway_connector_id.strip():
            raise ValueError("gateway_connector_id is required")
        if not defer_network_analysis:
            raise ValueError("bank batch ingestion requires deferred network analysis")

        prepared: list[tuple[EventInput, Any | None, str, str]] = []
        seen_ids: set[str] = set()
        for event, detection in records:
            event_id = str(event.event_id)
            if event_id in seen_ids:
                raise ValueError("a batch must not contain duplicate event_id values")
            seen_ids.add(event_id)
            payload = event.model_dump(mode="json")
            canonical = json.dumps(
                payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            )
            payload_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            prepared.append((event, detection, event_id, payload_hash))

        received_at = _utc_now()
        results: list[dict[str, Any]] = []
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            tenant = connection.execute(
                "SELECT status FROM enterprise_tenants WHERE tenant_id=?",
                (context.tenant_id,),
            ).fetchone()
            if tenant is None or tenant["status"] != "active":
                raise PermissionError("tenant is not active")

            for event, detection, event_id, payload_hash in prepared:
                existing = connection.execute(
                    """
                    SELECT payload_hash FROM enterprise_events
                    WHERE tenant_id=? AND event_id=?
                    """,
                    (context.tenant_id, event_id),
                ).fetchone()
                if existing is not None:
                    if existing["payload_hash"] != payload_hash:
                        raise IdempotencyConflict(
                            "event_id has already been used for a different payload"
                        )
                    results.append({"event_id": event_id, "duplicate": True})
                    continue

                connection.execute(
                    """
                    INSERT INTO enterprise_events(
                        tenant_id, event_id, event_type, occurred_at, received_at,
                        source, subject_ref, correlation_id, attributes_json, payload_hash
                    ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        context.tenant_id, event_id, event.event_type.value,
                        event.occurred_at.isoformat(), received_at, event.source,
                        event.subject_ref,
                        str(event.correlation_id) if event.correlation_id else None,
                        json.dumps(event.attributes, sort_keys=True, separators=(",", ":")),
                        payload_hash,
                    ),
                )
                if detection is not None:
                    self._insert_detection(
                        connection,
                        tenant_id=context.tenant_id,
                        event_id=event_id,
                        detection=detection,
                        created_at=received_at,
                        actor_id=context.actor_id,
                    )

                connection.execute(
                    """
                    INSERT INTO enterprise_network_outbox(
                        tenant_id, event_id, status, attempts, created_at, updated_at
                    ) VALUES(?, ?, 'pending', 0, ?, ?)
                    ON CONFLICT(tenant_id, event_id) DO NOTHING
                    """,
                    (context.tenant_id, event_id, received_at, received_at),
                )
                connection.execute(
                    """
                    INSERT INTO enterprise_tenant_audit(
                        tenant_id, actor_id, action, entity_ref, occurred_at, details_json
                    ) VALUES(?, ?, 'EVENT_INGESTED', ?, ?, ?)
                    """,
                    (
                        context.tenant_id, context.actor_id, event_id, received_at,
                        json.dumps(
                            {
                                "event_type": event.event_type.value,
                                "source": event.source,
                                "analysis_performed": detection is not None,
                                "assessment_modules": (
                                    [detection.module.value] if detection is not None else []
                                ),
                                "network_analysis_performed": False,
                                "graph_edges_added": 0,
                                "ingestion_mode": "signed_bank_batch",
                            },
                            sort_keys=True,
                        ),
                    ),
                )
                results.append({"event_id": event_id, "duplicate": False})

            for index, ((event, _detection, event_id, _payload_hash), result) in enumerate(
                zip(prepared, results)
            ):
                self._record_gateway_ingestion_in_transaction(
                    connection,
                    tenant_id=context.tenant_id,
                    connector_id=gateway_connector_id,
                    event_id=event_id,
                    event_type=event.event_type.value,
                    duplicate=bool(result["duplicate"]),
                    key_version=gateway_key_version,
                    occurred_at=received_at,
                    update_last_seen=index == 0,
                )

            connection.commit()
            return results
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _event_row(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "event_id": row["event_id"],
            "event_type": row["event_type"],
            "occurred_at": row["occurred_at"],
            "received_at": row["received_at"],
            "source": row["source"],
            "subject_ref": row["subject_ref"],
            "correlation_id": row["correlation_id"],
            "attributes": json.loads(row["attributes_json"]),
        }


    def get_assessments_batch(
        self,
        tenant_id: str,
        event_ids: list[str],
        *,
        module_key: str = "banking",
    ) -> dict[str, dict[str, Any]]:
        """Read all assessments and related alerts for a bounded batch in one query."""
        if not event_ids:
            return {}
        if len(event_ids) > 25 or len(set(event_ids)) != len(event_ids):
            raise ValueError("assessment batch must contain 1–25 unique event IDs")
        placeholders = ",".join("?" for _ in event_ids)
        connection = self.connect()
        try:
            rows = connection.execute(
                f"""
                SELECT s.assessment_id, s.event_id, s.module_key, s.detector_version,
                       s.priority_score, s.severity, s.findings_json, s.explanation,
                       s.needs_human_review, s.created_at,
                       a.alert_id, a.status AS alert_status
                FROM enterprise_assessments s
                LEFT JOIN enterprise_alerts a
                  ON a.tenant_id=s.tenant_id AND a.assessment_id=s.assessment_id
                WHERE s.tenant_id=? AND s.module_key=?
                  AND s.event_id IN ({placeholders})
                """,
                (tenant_id, module_key, *event_ids),
            ).fetchall()
            output: dict[str, dict[str, Any]] = {}
            for row in rows:
                output[row["event_id"]] = {
                    "assessment_id": row["assessment_id"],
                    "event_id": row["event_id"],
                    "module": row["module_key"],
                    "detector_version": row["detector_version"],
                    "priority_score": row["priority_score"],
                    "severity": row["severity"],
                    "findings": json.loads(row["findings_json"]),
                    "explanation": row["explanation"],
                    "needs_human_review": bool(row["needs_human_review"]),
                    "created_at": row["created_at"],
                    "alert": (
                        {"alert_id": row["alert_id"], "status": row["alert_status"]}
                        if row["alert_id"] else None
                    ),
                    "score_semantics": (
                        "Operational priority score, not a calibrated probability of fraud."
                    ),
                }
            return output
        finally:
            connection.close()

    def get_assessment(
        self,
        tenant_id: str,
        event_id: str,
        *,
        module_key: str | None = None,
    ) -> dict[str, Any] | None:
        connection = self.connect()
        try:
            row = connection.execute(
                """
                SELECT assessment_id, event_id, module_key, detector_version,
                       priority_score, severity, findings_json, explanation,
                       needs_human_review, created_at
                FROM enterprise_assessments
                WHERE tenant_id=? AND event_id=? AND (? IS NULL OR module_key=?)
                ORDER BY CASE WHEN module_key='banking' THEN 0 ELSE 1 END
                LIMIT 1
                """,
                (tenant_id, event_id, module_key, module_key),
            ).fetchone()
            if row is None:
                return None
            alert = connection.execute(
                """
                SELECT alert_id, status FROM enterprise_alerts
                WHERE tenant_id=? AND assessment_id=?
                """,
                (tenant_id, row["assessment_id"]),
            ).fetchone()
            return {
                "assessment_id": row["assessment_id"],
                "event_id": row["event_id"],
                "module": row["module_key"],
                "detector_version": row["detector_version"],
                "priority_score": row["priority_score"],
                "severity": row["severity"],
                "findings": json.loads(row["findings_json"]),
                "explanation": row["explanation"],
                "needs_human_review": bool(row["needs_human_review"]),
                "created_at": row["created_at"],
                "alert": (
                    {"alert_id": alert["alert_id"], "status": alert["status"]}
                    if alert else None
                ),
                "score_semantics": "Operational priority score, not a calibrated probability of fraud.",
            }
        finally:
            connection.close()

    def list_alerts(self, tenant_id: str, *, limit: int = 100, offset: int = 0) -> dict[str, Any]:
        connection = self.connect()
        try:
            rows = connection.execute(
                """
                SELECT a.alert_id, a.event_id, a.assessment_id, a.status, a.created_at,
                       a.review_label, a.reviewed_by, a.reviewed_at,
                       s.module_key, s.priority_score, s.severity, s.detector_version
                FROM enterprise_alerts a
                JOIN enterprise_assessments s
                  ON s.tenant_id=a.tenant_id AND s.assessment_id=a.assessment_id
                WHERE a.tenant_id=?
                ORDER BY a.created_at DESC, a.alert_id
                LIMIT ? OFFSET ?
                """,
                (tenant_id, limit, offset),
            ).fetchall()
            count = connection.execute(
                "SELECT COUNT(*) FROM enterprise_alerts WHERE tenant_id=?",
                (tenant_id,),
            ).fetchone()[0]
            return {"items": [dict(row) for row in rows], "count": count}
        finally:
            connection.close()

    def get_alert(self, tenant_id: str, alert_id: str) -> dict[str, Any] | None:
        connection = self.connect()
        try:
            row = connection.execute(
                """
                SELECT a.alert_id, a.event_id, a.assessment_id, a.status, a.created_at,
                       a.review_label, a.review_note, a.reviewed_by, a.reviewed_at,
                       s.module_key, s.priority_score, s.severity, s.detector_version,
                       s.findings_json, s.explanation, s.needs_human_review
                FROM enterprise_alerts a
                JOIN enterprise_assessments s
                  ON s.tenant_id=a.tenant_id AND s.assessment_id=a.assessment_id
                WHERE a.tenant_id=? AND a.alert_id=?
                """,
                (tenant_id, alert_id),
            ).fetchone()
            if row is None:
                return None
            result = dict(row)
            result["findings"] = json.loads(result.pop("findings_json"))
            result["needs_human_review"] = bool(result["needs_human_review"])
            result["score_semantics"] = "Operational priority score, not a calibrated probability of fraud."
            return result
        finally:
            connection.close()

    def review_alert(
        self,
        *,
        tenant_id: str,
        alert_id: str,
        actor_id: str,
        label: str,
        note: str,
    ) -> bool:
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT status FROM enterprise_alerts
                WHERE tenant_id=? AND alert_id=?
                """,
                (tenant_id, alert_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return False
            old_status = row["status"]
            target_status = "triaged" if old_status == "new" else old_status
            now = _utc_now()
            connection.execute(
                """
                UPDATE enterprise_alerts
                SET review_label=?, review_note=?, reviewed_by=?, reviewed_at=?, status=?
                WHERE tenant_id=? AND alert_id=?
                """,
                (label, note.strip(), actor_id, now, target_status, tenant_id, alert_id),
            )
            if old_status != target_status:
                connection.execute(
                    """
                    INSERT INTO enterprise_alert_status_history(
                        tenant_id, history_id, alert_id, from_status, to_status,
                        actor_id, reason, created_at
                    ) VALUES(?, ?, ?, ?, ?, ?, 'analyst_feedback_submitted', ?)
                    """,
                    (tenant_id, str(uuid4()), alert_id, old_status, target_status, actor_id, now),
                )
            connection.execute(
                """
                INSERT INTO enterprise_tenant_audit(
                    tenant_id, actor_id, action, entity_ref, occurred_at, details_json
                ) VALUES(?, ?, 'ALERT_REVIEWED', ?, ?, ?)
                """,
                (
                    tenant_id, actor_id, alert_id, now,
                    json.dumps({"label": label, "note_length": len(note)}, sort_keys=True),
                ),
            )
            connection.commit()
            return True
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def add_case_note(
        self,
        *,
        tenant_id: str,
        alert_id: str,
        actor_id: str,
        note_text: str,
    ) -> dict[str, Any] | None:
        clean_note = note_text.strip()
        if not clean_note:
            raise ValueError("case note must not be blank")
        if len(clean_note) > 2000:
            raise ValueError("case note must not exceed 2000 characters")
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            alert = connection.execute(
                "SELECT alert_id FROM enterprise_alerts WHERE tenant_id=? AND alert_id=?",
                (tenant_id, alert_id),
            ).fetchone()
            if alert is None:
                connection.rollback()
                return None
            note_id = str(uuid4())
            now = _utc_now()
            connection.execute(
                """
                INSERT INTO enterprise_case_notes(
                    tenant_id, note_id, alert_id, actor_id, note_text, created_at
                ) VALUES(?, ?, ?, ?, ?, ?)
                """,
                (tenant_id, note_id, alert_id, actor_id, clean_note, now),
            )
            connection.execute(
                """
                INSERT INTO enterprise_tenant_audit(
                    tenant_id, actor_id, action, entity_ref, occurred_at, details_json
                ) VALUES(?, ?, 'CASE_NOTE_ADDED', ?, ?, ?)
                """,
                (
                    tenant_id, actor_id, alert_id, now,
                    json.dumps({"note_id": note_id, "note_length": len(clean_note)}),
                ),
            )
            connection.commit()
            return {
                "note_id": note_id,
                "alert_id": alert_id,
                "actor_id": actor_id,
                "note_text": clean_note,
                "created_at": now,
            }
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def update_alert_status(
        self,
        *,
        tenant_id: str,
        alert_id: str,
        actor_id: str,
        new_status: str,
        reason: str = "",
    ) -> dict[str, Any] | None:
        allowed = {
            "new": {"triaged", "investigating"},
            "triaged": {"investigating", "resolved"},
            "investigating": {"resolved"},
            "resolved": {"investigating"},
        }
        if new_status not in allowed:
            raise InvalidAlertTransition("unsupported target status")
        clean_reason = reason.strip()
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT status FROM enterprise_alerts
                WHERE tenant_id=? AND alert_id=?
                """,
                (tenant_id, alert_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None
            old_status = row["status"]
            if new_status not in allowed.get(old_status, set()):
                connection.rollback()
                raise InvalidAlertTransition(
                    f"cannot transition alert from {old_status} to {new_status}"
                )
            if new_status == "resolved" and not clean_reason:
                connection.rollback()
                raise InvalidAlertTransition("a resolution reason is required")
            if old_status == "resolved" and new_status == "investigating" and not clean_reason:
                connection.rollback()
                raise InvalidAlertTransition("a reopening reason is required")
            now = _utc_now()
            connection.execute(
                """
                UPDATE enterprise_alerts
                SET status=?, reviewed_by=?, reviewed_at=?
                WHERE tenant_id=? AND alert_id=?
                """,
                (new_status, actor_id, now, tenant_id, alert_id),
            )
            connection.execute(
                """
                INSERT INTO enterprise_alert_status_history(
                    tenant_id, history_id, alert_id, from_status, to_status,
                    actor_id, reason, created_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    tenant_id, str(uuid4()), alert_id, old_status, new_status,
                    actor_id, clean_reason, now,
                ),
            )
            connection.execute(
                """
                INSERT INTO enterprise_tenant_audit(
                    tenant_id, actor_id, action, entity_ref, occurred_at, details_json
                ) VALUES(?, ?, 'ALERT_STATUS_CHANGED', ?, ?, ?)
                """,
                (
                    tenant_id, actor_id, alert_id, now,
                    json.dumps({
                        "from_status": old_status,
                        "to_status": new_status,
                        "reason_length": len(clean_reason),
                    }),
                ),
            )
            connection.commit()
            return {
                "alert_id": alert_id,
                "from_status": old_status,
                "status": new_status,
                "actor_id": actor_id,
                "reason": clean_reason,
                "changed_at": now,
            }
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _safe_case_attributes(event_type: str, attributes: dict[str, Any]) -> dict[str, Any]:
        from app.core.events import EventType
        from app.models.ensemble import STRUCTURED_FEATURE_ALLOWLIST

        try:
            allowed = STRUCTURED_FEATURE_ALLOWLIST.get(EventType(event_type), frozenset())
        except ValueError:
            allowed = frozenset()
        return {
            key: value
            for key, value in attributes.items()
            if key in allowed and not key.endswith("_ref")
        }

    @staticmethod
    def _recommended_checks(findings: list[dict[str, Any]]) -> list[dict[str, str]]:
        recommendations = {
            "BANK_TXN_NEW_BENEFICIARY_HIGH_AMOUNT": (
                "Verify the beneficiary-addition history and transfer context through the bank's approved customer-verification process."
            ),
            "BANK_TXN_NEW_BENEFICIARY": (
                "Check when the beneficiary was added and whether the transfer matches the customer's expected activity."
            ),
            "BANK_TXN_VELOCITY_HIGH": (
                "Compare the transfer sequence with the customer's authorised transaction baseline and channel context."
            ),
            "BANK_TXN_VELOCITY_ELEVATED": (
                "Review the time spacing and purpose of the recent transactions before escalation."
            ),
            "BANK_TXN_SHARED_DEVICE_SIGNAL": (
                "Confirm whether the device is legitimately shared by a household, agent or business user."
            ),
            "BANK_TXN_CONTEXT_MISMATCH": (
                "Validate the source location and session telemetry; check for known device or network limitations."
            ),
            "BANK_AUTH_FAILED_LOGINS_NEW_DEVICE": (
                "Review authentication logs, session creation, MFA outcomes and the timing of the device change."
            ),
            "BANK_AUTH_RECENT_RESET_PRIVILEGED_ACTION": (
                "Verify the password-reset request and the identity behind the subsequent privileged action."
            ),
            "NETWORK_BENEFICIARY_FAN_IN": (
                "Establish the legitimate purpose of the shared beneficiary and review the timing and source of inbound transfers."
            ),
            "NETWORK_ACCOUNT_FAN_OUT": (
                "Check whether the source account is expected to distribute funds to several beneficiaries."
            ),
            "NETWORK_SHARED_DEVICE_CLUSTER": (
                "Determine whether the shared device belongs to an authorised agent, household or business environment."
            ),
            "NETWORK_RAPID_PASS_THROUGH": (
                "Compare incoming and onward transfer times, amounts, currencies and the customer's expected payment purpose."
            ),
        }
        output: list[dict[str, str]] = []
        seen: set[str] = set()
        for finding in findings:
            code = str(finding.get("code", ""))
            recommendation = recommendations.get(code)
            if recommendation and code not in seen:
                output.append({"finding_code": code, "recommended_check": recommendation})
                seen.add(code)
        return output

    def get_investigation_case(self, tenant_id: str, alert_id: str) -> dict[str, Any] | None:
        connection = self.connect()
        try:
            root = connection.execute(
                """
                SELECT
                    a.alert_id, a.event_id, a.assessment_id, a.status, a.created_at,
                    a.review_label, a.review_note, a.reviewed_by, a.reviewed_at,
                    s.module_key, s.detector_version, s.priority_score, s.severity,
                    s.findings_json, s.explanation, s.needs_human_review,
                    e.event_type, e.occurred_at, e.received_at, e.source,
                    e.subject_ref, e.correlation_id, e.attributes_json
                FROM enterprise_alerts a
                JOIN enterprise_assessments s
                  ON s.tenant_id=a.tenant_id AND s.assessment_id=a.assessment_id
                JOIN enterprise_events e
                  ON e.tenant_id=a.tenant_id AND e.event_id=a.event_id
                WHERE a.tenant_id=? AND a.alert_id=?
                """,
                (tenant_id, alert_id),
            ).fetchone()
            if root is None:
                return None

            trigger_event_id = root["event_id"]
            trigger_time = datetime.fromisoformat(root["occurred_at"].replace("Z", "+00:00"))
            if trigger_time.tzinfo is None:
                raise ValueError("stored event timestamp is missing timezone information")
            window_start = (trigger_time - timedelta(hours=24)).astimezone(timezone.utc).isoformat()
            window_end = (trigger_time + timedelta(hours=24)).astimezone(timezone.utc).isoformat()

            direct_edges = connection.execute(
                """
                SELECT edge_id, event_id, source_node_id, source_type,
                       target_node_id, target_type, relationship_type,
                       occurred_at, amount_minor, currency
                FROM enterprise_graph_edges
                WHERE tenant_id=? AND event_id=?
                ORDER BY occurred_at, edge_id
                """,
                (tenant_id, trigger_event_id),
            ).fetchall()
            node_ids = {
                node_id
                for edge in direct_edges
                for node_id in (edge["source_node_id"], edge["target_node_id"])
            }
            edge_by_id = {edge["edge_id"]: dict(edge) for edge in direct_edges}
            if node_ids:
                placeholders = ",".join("?" for _ in node_ids)
                related_edges = connection.execute(
                    f"""
                    SELECT edge_id, event_id, source_node_id, source_type,
                           target_node_id, target_type, relationship_type,
                           occurred_at, amount_minor, currency
                    FROM enterprise_graph_edges
                    WHERE tenant_id=?
                      AND occurred_at>=? AND occurred_at<=?
                      AND (
                        source_node_id IN ({placeholders})
                        OR target_node_id IN ({placeholders})
                      )
                    ORDER BY occurred_at, edge_id
                    LIMIT 200
                    """,
                    (tenant_id, window_start, window_end, *node_ids, *node_ids),
                ).fetchall()
                for edge in related_edges:
                    edge_by_id[edge["edge_id"]] = dict(edge)

            graph_edges = sorted(
                edge_by_id.values(),
                key=lambda item: (item["occurred_at"], item["edge_id"]),
            )
            event_ids = list(dict.fromkeys(
                [trigger_event_id] + [edge["event_id"] for edge in graph_edges]
            ))[:50]
            event_placeholders = ",".join("?" for _ in event_ids)
            event_rows = connection.execute(
                f"""
                SELECT event_id, event_type, occurred_at, received_at, source,
                       subject_ref, correlation_id, attributes_json
                FROM enterprise_events
                WHERE tenant_id=? AND event_id IN ({event_placeholders})
                ORDER BY occurred_at, event_id
                """,
                (tenant_id, *event_ids),
            ).fetchall()

            assessments_by_event: dict[str, list[dict[str, Any]]] = {}
            if event_ids:
                assessment_rows = connection.execute(
                    f"""
                    SELECT assessment_id, event_id, module_key, detector_version,
                           priority_score, severity, findings_json, explanation,
                           needs_human_review, created_at
                    FROM enterprise_assessments
                    WHERE tenant_id=? AND event_id IN ({event_placeholders})
                    ORDER BY created_at, module_key
                    """,
                    (tenant_id, *event_ids),
                ).fetchall()
                for item in assessment_rows:
                    assessments_by_event.setdefault(item["event_id"], []).append({
                        "assessment_id": item["assessment_id"],
                        "module": item["module_key"],
                        "detector_version": item["detector_version"],
                        "priority_score": item["priority_score"],
                        "severity": item["severity"],
                        "findings": json.loads(item["findings_json"]),
                        "explanation": item["explanation"],
                        "needs_human_review": bool(item["needs_human_review"]),
                        "created_at": item["created_at"],
                        "score_semantics": "Operational priority score, not a calibrated probability of fraud.",
                    })

            timeline = []
            for item in event_rows:
                attributes = json.loads(item["attributes_json"])
                timeline.append({
                    "event_id": item["event_id"],
                    "event_type": item["event_type"],
                    "occurred_at": item["occurred_at"],
                    "received_at": item["received_at"],
                    "source": item["source"],
                    "attributes": self._safe_case_attributes(item["event_type"], attributes),
                    "assessments": assessments_by_event.get(item["event_id"], []),
                    "is_trigger_event": item["event_id"] == trigger_event_id,
                })

            note_rows = connection.execute(
                """
                SELECT note_id, actor_id, note_text, created_at
                FROM enterprise_case_notes
                WHERE tenant_id=? AND alert_id=?
                ORDER BY created_at, note_id
                """,
                (tenant_id, alert_id),
            ).fetchall()
            status_rows = connection.execute(
                """
                SELECT from_status, to_status, actor_id, reason, created_at
                FROM enterprise_alert_status_history
                WHERE tenant_id=? AND alert_id=?
                ORDER BY created_at, history_id
                """,
                (tenant_id, alert_id),
            ).fetchall()

            findings = json.loads(root["findings_json"])
            related_event_count = max(0, len(event_rows) - 1)
            root_assessment = {
                "assessment_id": root["assessment_id"],
                "module": root["module_key"],
                "detector_version": root["detector_version"],
                "priority_score": root["priority_score"],
                "severity": root["severity"],
                "findings": findings,
                "explanation": root["explanation"],
                "needs_human_review": bool(root["needs_human_review"]),
                "score_semantics": "Operational priority score, not a calibrated probability of fraud.",
            }
            narrative = [
                f"This case was opened from a {root['module_key']} alert with {root['severity']} severity and an operational priority score of {root['priority_score']}/100.",
                f"The stored evidence bundle contains {len(event_rows)} event record(s), including {related_event_count} related event record(s), and {len(graph_edges)} pseudonymous graph relationship(s) within a 24-hour window around the trigger event.",
                "This summary is generated only from records stored for the authenticated tenant. It does not use external intelligence or establish that any person or account committed fraud.",
            ]
            trigger = next((item for item in timeline if item["is_trigger_event"]), None)
            return {
                "case_id": alert_id,
                "alert": {
                    "alert_id": root["alert_id"],
                    "event_id": trigger_event_id,
                    "status": root["status"],
                    "created_at": root["created_at"],
                    "review_label": root["review_label"],
                    "review_note": root["review_note"],
                    "reviewed_by": root["reviewed_by"],
                    "reviewed_at": root["reviewed_at"],
                },
                "trigger_event": trigger,
                "trigger_assessment": root_assessment,
                "evidence_timeline": timeline,
                "graph_relationships": graph_edges,
                "investigator_summary": {
                    "title": "Evidence-grounded investigation brief",
                    "facts": narrative,
                    "limitations": [
                        "Reference tokens are omitted from the timeline; graph IDs are pseudonymous and do not identify customers.",
                        "Related-event selection is limited to a 24-hour window around graph nodes directly connected to the trigger event, with a maximum of 200 graph edges and 50 event records.",
                        "The brief is deterministic and does not independently verify source records.",
                        "No automatic payment, account or customer action is performed.",
                    ],
                },
                "recommended_checks": self._recommended_checks(findings),
                "case_notes": [dict(row) for row in note_rows],
                "status_history": [dict(row) for row in status_rows],
                "generated_at": _utc_now(),
            }
        finally:
            connection.close()

    def _intelligence_digest(
        self,
        consortium_id: str,
        entity_type: IntelligenceEntityType,
        opaque_reference: str,
    ) -> str:
        key = self.intelligence_hmac_key
        if key is None:
            key = os.getenv("FRAUDSHIELD_INTEL_HMAC_KEY", "")
        if isinstance(key, str):
            key = key.encode("utf-8")
        return intelligence_reference_digest(
            consortium_id=consortium_id,
            entity_type=entity_type,
            opaque_reference=opaque_reference,
            key=key,
        )

    @staticmethod
    def _case_contains_intelligence_reference(
        connection: sqlite3.Connection,
        *,
        tenant_id: str,
        event_id: str,
        findings_json: str,
        entity_type: IntelligenceEntityType,
        opaque_reference: str,
    ) -> bool:
        """Require a proposed/query token to occur in the local case's graph evidence.

        The consortium token must also be an approved opaque token. This check prevents
        a tenant from attaching an unrelated token to a valid alert or using an unrelated
        local case as a lookup oracle.
        """
        graph_types: dict[IntelligenceEntityType, tuple[str, ...]] = {
            IntelligenceEntityType.ACCOUNT: ("account",),
            IntelligenceEntityType.BENEFICIARY: ("account", "wallet"),
            IntelligenceEntityType.DEVICE: ("device",),
            IntelligenceEntityType.WALLET: ("wallet",),
            IntelligenceEntityType.MERCHANT: ("merchant",),
            IntelligenceEntityType.AGENT: ("agent",),
        }
        node_types = graph_types[entity_type]
        node_ids = tuple(
            pseudonymous_node_id(tenant_id, node_type, opaque_reference)
            for node_type in node_types
        )

        evidence_event_ids = {event_id}
        findings = json.loads(findings_json)
        if isinstance(findings, list):
            for finding in findings:
                if not isinstance(finding, dict):
                    continue
                references = finding.get("evidence_refs", [])
                if not isinstance(references, list):
                    continue
                for reference in references:
                    if isinstance(reference, str) and reference.startswith("event:"):
                        candidate = reference.removeprefix("event:").strip()
                        if candidate:
                            evidence_event_ids.add(candidate)

        event_placeholders = ",".join("?" for _ in evidence_event_ids)
        node_placeholders = ",".join("?" for _ in node_ids)
        row = connection.execute(
            f"""
            SELECT 1
            FROM enterprise_graph_edges
            WHERE tenant_id=?
              AND event_id IN ({event_placeholders})
              AND (
                source_node_id IN ({node_placeholders})
                OR target_node_id IN ({node_placeholders})
              )
            LIMIT 1
            """,
            (
                tenant_id,
                *sorted(evidence_event_ids),
                *node_ids,
                *node_ids,
            ),
        ).fetchone()
        return row is not None

    @staticmethod
    def _intelligence_audit(
        connection: sqlite3.Connection,
        *,
        tenant_id: str,
        actor_id: str,
        action: str,
        entity_ref: str,
        details: dict[str, Any],
        occurred_at: str | None = None,
    ) -> None:
        connection.execute(
            """
            INSERT INTO enterprise_tenant_audit(
                tenant_id, actor_id, action, entity_ref, occurred_at, details_json
            ) VALUES(?, ?, ?, ?, ?, ?)
            """,
            (
                tenant_id, actor_id, action, entity_ref, occurred_at or _utc_now(),
                json.dumps(details, sort_keys=True, separators=(",", ":")),
            ),
        )

    def create_intelligence_consortium(
        self,
        *,
        display_name: str,
        policy_version: str,
        minimum_independent_sources: int,
        actor_id: str,
    ) -> dict[str, Any]:
        clean_name = display_name.strip()
        clean_policy = policy_version.strip()
        if not 3 <= len(clean_name) <= 120:
            raise ValueError("display_name must be 3–120 characters")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._:-]{1,39}", clean_policy):
            raise ValueError("policy_version must be a short version identifier")
        if not 2 <= minimum_independent_sources <= 5:
            raise ValueError("minimum_independent_sources must be between 2 and 5")
        consortium_id = str(uuid4())
        now = _utc_now()
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO enterprise_intelligence_consortia(
                    consortium_id, display_name, status, policy_version,
                    minimum_independent_sources, created_by, created_at
                ) VALUES(?, ?, 'active', ?, ?, ?, ?)
                """,
                (
                    consortium_id, clean_name, clean_policy,
                    minimum_independent_sources, actor_id, now,
                ),
            )
            self._intelligence_audit(
                connection,
                tenant_id="__platform__",
                actor_id=actor_id,
                action="INTELLIGENCE_CONSORTIUM_CREATED",
                entity_ref=consortium_id,
                details={"policy_version": clean_policy, "minimum_independent_sources": minimum_independent_sources},
                occurred_at=now,
            )
            connection.commit()
            return {
                "consortium_id": consortium_id,
                "display_name": clean_name,
                "status": "active",
                "policy_version": clean_policy,
                "minimum_independent_sources": minimum_independent_sources,
                "created_at": now,
            }
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def request_intelligence_membership(
        self,
        *,
        consortium_id: str,
        tenant_id: str,
        actor_id: str,
        agreement_version: str,
    ) -> dict[str, Any]:
        clean_version = agreement_version.strip()
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            consortium = connection.execute(
                """
                SELECT display_name, status, policy_version, minimum_independent_sources
                FROM enterprise_intelligence_consortia WHERE consortium_id=?
                """,
                (consortium_id,),
            ).fetchone()
            tenant = connection.execute(
                "SELECT status FROM enterprise_tenants WHERE tenant_id=?",
                (tenant_id,),
            ).fetchone()
            if consortium is None or consortium["status"] != "active":
                raise ValueError("active consortium not found")
            if tenant is None or tenant["status"] != "active":
                raise ValueError("active tenant not found")
            if clean_version != consortium["policy_version"]:
                raise ValueError("agreement_version must match the current consortium policy version")
            existing = connection.execute(
                """
                SELECT status, agreement_version FROM enterprise_intelligence_memberships
                WHERE consortium_id=? AND tenant_id=?
                """,
                (consortium_id, tenant_id),
            ).fetchone()
            if existing and existing["status"] == "active":
                raise ValueError("tenant is already an active consortium member")
            now = _utc_now()
            connection.execute(
                """
                INSERT INTO enterprise_intelligence_memberships(
                    consortium_id, tenant_id, status, agreement_version,
                    requested_by, requested_at, approved_by, approved_at,
                    revoked_by, revoked_at
                ) VALUES(?, ?, 'pending', ?, ?, ?, NULL, NULL, NULL, NULL)
                ON CONFLICT(consortium_id, tenant_id) DO UPDATE SET
                    status='pending',
                    agreement_version=excluded.agreement_version,
                    requested_by=excluded.requested_by,
                    requested_at=excluded.requested_at,
                    approved_by=NULL,
                    approved_at=NULL,
                    revoked_by=NULL,
                    revoked_at=NULL
                """,
                (consortium_id, tenant_id, clean_version, actor_id, now),
            )
            self._intelligence_audit(
                connection, tenant_id=tenant_id, actor_id=actor_id,
                action="INTELLIGENCE_MEMBERSHIP_REQUESTED",
                entity_ref=consortium_id,
                details={"agreement_version": clean_version},
                occurred_at=now,
            )
            connection.commit()
            return {
                "consortium_id": consortium_id,
                "consortium_name": consortium["display_name"],
                "tenant_id": tenant_id,
                "status": "pending",
                "agreement_version": clean_version,
                "requested_at": now,
            }
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def approve_intelligence_membership(
        self,
        *,
        consortium_id: str,
        tenant_id: str,
        actor_id: str,
    ) -> dict[str, Any] | None:
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT status, requested_by, agreement_version
                FROM enterprise_intelligence_memberships
                WHERE consortium_id=? AND tenant_id=?
                """,
                (consortium_id, tenant_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None
            if row["status"] != "pending":
                raise ValueError("only pending memberships can be approved")
            if row["requested_by"] == actor_id:
                raise ValueError("membership approval requires a different authorised reviewer")
            now = _utc_now()
            connection.execute(
                """
                UPDATE enterprise_intelligence_memberships
                SET status='active', approved_by=?, approved_at=?
                WHERE consortium_id=? AND tenant_id=? AND status='pending'
                """,
                (actor_id, now, consortium_id, tenant_id),
            )
            self._intelligence_audit(
                connection, tenant_id=tenant_id, actor_id=actor_id,
                action="INTELLIGENCE_MEMBERSHIP_APPROVED",
                entity_ref=consortium_id,
                details={"agreement_version": row["agreement_version"]},
                occurred_at=now,
            )
            connection.commit()
            return {
                "consortium_id": consortium_id,
                "tenant_id": tenant_id,
                "status": "active",
                "agreement_version": row["agreement_version"],
                "approved_by": actor_id,
                "approved_at": now,
            }
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def revoke_intelligence_membership(
        self,
        *,
        consortium_id: str,
        tenant_id: str,
        actor_id: str,
        reason_code: str,
    ) -> dict[str, Any] | None:
        allowed_reasons = {"agreement_withdrawn", "membership_review", "governance_request"}
        if reason_code not in allowed_reasons:
            raise ValueError("unsupported membership revocation reason")
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT status FROM enterprise_intelligence_memberships
                WHERE consortium_id=? AND tenant_id=?
                """,
                (consortium_id, tenant_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None
            if row["status"] == "revoked":
                connection.rollback()
                return {"consortium_id": consortium_id, "tenant_id": tenant_id, "status": "revoked"}
            now = _utc_now()
            connection.execute(
                """
                UPDATE enterprise_intelligence_memberships
                SET status='revoked', revoked_by=?, revoked_at=?
                WHERE consortium_id=? AND tenant_id=?
                """,
                (actor_id, now, consortium_id, tenant_id),
            )
            # Contributions are no longer eligible for consortium queries after exit.
            connection.execute(
                """
                UPDATE enterprise_shared_intelligence
                SET status='revoked', revoked_by=?, revoked_at=?,
                    revoke_reason_code='governance_request'
                WHERE consortium_id=? AND contributor_tenant_id=?
                  AND status IN ('pending', 'active')
                """,
                (actor_id, now, consortium_id, tenant_id),
            )
            self._intelligence_audit(
                connection, tenant_id=tenant_id, actor_id=actor_id,
                action="INTELLIGENCE_MEMBERSHIP_REVOKED",
                entity_ref=consortium_id,
                details={"reason_code": reason_code},
                occurred_at=now,
            )
            connection.commit()
            return {
                "consortium_id": consortium_id, "tenant_id": tenant_id,
                "status": "revoked", "revoked_by": actor_id, "revoked_at": now,
            }
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def withdraw_intelligence_membership(
        self,
        *,
        consortium_id: str,
        tenant_id: str,
        actor_id: str,
    ) -> dict[str, Any] | None:
        return self.revoke_intelligence_membership(
            consortium_id=consortium_id,
            tenant_id=tenant_id,
            actor_id=actor_id,
            reason_code="agreement_withdrawn",
        )

    def list_intelligence_memberships(self, tenant_id: str) -> list[dict[str, Any]]:
        connection = self.connect()
        try:
            rows = connection.execute(
                """
                SELECT m.consortium_id, c.display_name, c.status AS consortium_status,
                       c.policy_version, c.minimum_independent_sources,
                       m.status, m.agreement_version, m.requested_at,
                       m.approved_at, m.revoked_at
                FROM enterprise_intelligence_memberships m
                JOIN enterprise_intelligence_consortia c
                  ON c.consortium_id=m.consortium_id
                WHERE m.tenant_id=?
                ORDER BY c.display_name
                """,
                (tenant_id,),
            ).fetchall()
            return [dict(row) for row in rows]
        finally:
            connection.close()

    def propose_shared_intelligence(
        self,
        *,
        consortium_id: str,
        context: Any,
        entity_type: IntelligenceEntityType,
        opaque_reference: str,
        pattern_code: str,
        source_alert_id: str,
        expires_in_days: int,
    ) -> dict[str, Any]:
        clean_code = validate_intelligence_pattern(pattern_code)
        if not 1 <= expires_in_days <= 90:
            raise ValueError("expires_in_days must be between 1 and 90")
        digest = self._intelligence_digest(consortium_id, entity_type, opaque_reference)
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            membership = connection.execute(
                """
                SELECT m.status, m.agreement_version, c.status AS consortium_status
                FROM enterprise_intelligence_memberships m
                JOIN enterprise_intelligence_consortia c
                  ON c.consortium_id=m.consortium_id
                WHERE m.consortium_id=? AND m.tenant_id=?
                """,
                (consortium_id, context.tenant_id),
            ).fetchone()
            if membership is None or membership["status"] != "active" or membership["consortium_status"] != "active":
                raise PermissionError("active approved consortium membership is required")
            source = connection.execute(
                """
                SELECT a.status, a.event_id, s.findings_json
                FROM enterprise_alerts a
                JOIN enterprise_assessments s
                  ON s.tenant_id=a.tenant_id AND s.assessment_id=a.assessment_id
                WHERE a.tenant_id=? AND a.alert_id=?
                """,
                (context.tenant_id, source_alert_id),
            ).fetchone()
            if source is None:
                raise ValueError("source_alert_id must refer to an alert in the authenticated tenant")
            if source["status"] not in {"investigating", "resolved"}:
                raise ValueError("source alert must be in investigating or resolved status before sharing")
            findings = json.loads(source["findings_json"])
            if clean_code not in {item.get("code") for item in findings}:
                raise ValueError("pattern_code must exist in the source alert findings")
            if not self._case_contains_intelligence_reference(
                connection,
                tenant_id=context.tenant_id,
                event_id=source["event_id"],
                findings_json=source["findings_json"],
                entity_type=entity_type,
                opaque_reference=opaque_reference,
            ):
                raise ValueError(
                    "opaque_reference must match an entity in the source alert's pseudonymous graph evidence"
                )
            indicator_id = str(uuid4())
            now = datetime.now(timezone.utc)
            expires_at = (now + timedelta(days=expires_in_days)).isoformat()
            connection.execute(
                """
                INSERT INTO enterprise_shared_intelligence(
                    indicator_id, consortium_id, contributor_tenant_id,
                    entity_type, reference_digest, pattern_code, source_alert_id,
                    agreement_version, status, proposed_by, proposed_at, expires_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?)
                """,
                (
                    indicator_id, consortium_id, context.tenant_id,
                    entity_type.value, digest, clean_code, source_alert_id,
                    membership["agreement_version"], context.actor_id,
                    now.isoformat(), expires_at,
                ),
            )
            self._intelligence_audit(
                connection, tenant_id=context.tenant_id, actor_id=context.actor_id,
                action="INTELLIGENCE_INDICATOR_PROPOSED",
                entity_ref=indicator_id,
                details={
                    "consortium_id": consortium_id,
                    "entity_type": entity_type.value,
                    "pattern_code": clean_code,
                    "expires_in_days": expires_in_days,
                    "source_alert_id": source_alert_id,
                },
                occurred_at=now.isoformat(),
            )
            connection.commit()
            return {
                "indicator_id": indicator_id,
                "consortium_id": consortium_id,
                "entity_type": entity_type.value,
                "pattern_code": clean_code,
                "severity": INTELLIGENCE_PATTERN_SEVERITY[clean_code],
                "status": "pending",
                "proposed_at": now.isoformat(),
                "expires_at": expires_at,
                "approval_rule": "A different authorised tenant administrator must approve this proposal.",
            }
        except sqlite3.IntegrityError as exc:
            if connection.in_transaction:
                connection.rollback()
            raise ValueError("this alert indicator has already been proposed") from exc
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def list_shared_intelligence_proposals(self, tenant_id: str) -> list[dict[str, Any]]:
        connection = self.connect()
        try:
            rows = connection.execute(
                """
                SELECT indicator_id, consortium_id, entity_type, pattern_code,
                       status, proposed_by, proposed_at, approved_by, approved_at,
                       expires_at, revoked_at, revoke_reason_code
                FROM enterprise_shared_intelligence
                WHERE contributor_tenant_id=?
                ORDER BY proposed_at DESC
                LIMIT 250
                """,
                (tenant_id,),
            ).fetchall()
            items = []
            for row in rows:
                item = dict(row)
                item["severity"] = INTELLIGENCE_PATTERN_SEVERITY[item["pattern_code"]]
                items.append(item)
            return items
        finally:
            connection.close()

    def approve_shared_intelligence(
        self,
        *,
        tenant_id: str,
        indicator_id: str,
        actor_id: str,
    ) -> dict[str, Any] | None:
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT i.consortium_id, i.status, i.proposed_by, i.pattern_code,
                       i.entity_type, i.expires_at, m.status AS membership_status,
                       c.status AS consortium_status
                FROM enterprise_shared_intelligence i
                JOIN enterprise_intelligence_memberships m
                  ON m.consortium_id=i.consortium_id
                 AND m.tenant_id=i.contributor_tenant_id
                JOIN enterprise_intelligence_consortia c
                  ON c.consortium_id=i.consortium_id
                WHERE i.indicator_id=? AND i.contributor_tenant_id=?
                """,
                (indicator_id, tenant_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None
            if row["status"] != "pending" or row["membership_status"] != "active" or row["consortium_status"] != "active":
                raise ValueError("only pending indicators from active members in an active consortium can be approved")
            if row["proposed_by"] == actor_id:
                raise ValueError("indicator approval requires a different authorised reviewer")
            if datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc):
                connection.execute(
                    "UPDATE enterprise_shared_intelligence SET status='expired' WHERE indicator_id=?",
                    (indicator_id,),
                )
                connection.commit()
                raise ValueError("indicator expiry has passed")
            now = _utc_now()
            connection.execute(
                """
                UPDATE enterprise_shared_intelligence
                SET status='active', approved_by=?, approved_at=?
                WHERE indicator_id=? AND contributor_tenant_id=? AND status='pending'
                """,
                (actor_id, now, indicator_id, tenant_id),
            )
            self._intelligence_audit(
                connection, tenant_id=tenant_id, actor_id=actor_id,
                action="INTELLIGENCE_INDICATOR_APPROVED",
                entity_ref=indicator_id,
                details={"consortium_id": row["consortium_id"], "pattern_code": row["pattern_code"]},
                occurred_at=now,
            )
            connection.commit()
            return {
                "indicator_id": indicator_id,
                "consortium_id": row["consortium_id"],
                "status": "active",
                "pattern_code": row["pattern_code"],
                "severity": INTELLIGENCE_PATTERN_SEVERITY[row["pattern_code"]],
                "approved_by": actor_id,
                "approved_at": now,
                "expires_at": row["expires_at"],
            }
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def revoke_shared_intelligence(
        self,
        *,
        tenant_id: str,
        indicator_id: str,
        actor_id: str,
        reason_code: str,
    ) -> dict[str, Any] | None:
        allowed_reasons = {"consent_withdrawn", "incorrect_indicator", "stale_indicator", "governance_request"}
        if reason_code not in allowed_reasons:
            raise ValueError("unsupported indicator revocation reason")
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT consortium_id, status FROM enterprise_shared_intelligence
                WHERE indicator_id=? AND contributor_tenant_id=?
                """,
                (indicator_id, tenant_id),
            ).fetchone()
            if row is None:
                connection.rollback()
                return None
            if row["status"] == "revoked":
                connection.rollback()
                return {"indicator_id": indicator_id, "status": "revoked"}
            if row["status"] not in {"pending", "active"}:
                raise ValueError("only pending or active indicators can be revoked")
            now = _utc_now()
            connection.execute(
                """
                UPDATE enterprise_shared_intelligence
                SET status='revoked', revoked_by=?, revoked_at=?, revoke_reason_code=?
                WHERE indicator_id=? AND contributor_tenant_id=?
                """,
                (actor_id, now, reason_code, indicator_id, tenant_id),
            )
            self._intelligence_audit(
                connection, tenant_id=tenant_id, actor_id=actor_id,
                action="INTELLIGENCE_INDICATOR_REVOKED",
                entity_ref=indicator_id,
                details={"consortium_id": row["consortium_id"], "reason_code": reason_code},
                occurred_at=now,
            )
            connection.commit()
            return {
                "indicator_id": indicator_id,
                "status": "revoked",
                "revoked_by": actor_id,
                "revoked_at": now,
                "reason_code": reason_code,
            }
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def query_shared_intelligence(
        self,
        *,
        consortium_id: str,
        context: Any,
        entity_type: IntelligenceEntityType,
        opaque_reference: str,
        case_alert_id: str,
        purpose: IntelligencePurpose,
    ) -> dict[str, Any]:
        digest = self._intelligence_digest(consortium_id, entity_type, opaque_reference)
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            consortium = connection.execute(
                """
                SELECT status, minimum_independent_sources
                FROM enterprise_intelligence_consortia
                WHERE consortium_id=?
                """,
                (consortium_id,),
            ).fetchone()
            membership = connection.execute(
                """
                SELECT status FROM enterprise_intelligence_memberships
                WHERE consortium_id=? AND tenant_id=?
                """,
                (consortium_id, context.tenant_id),
            ).fetchone()
            if consortium is None or consortium["status"] != "active" or membership is None or membership["status"] != "active":
                raise PermissionError("active approved consortium membership is required")
            local_case = connection.execute(
                """
                SELECT a.status, a.event_id, s.findings_json
                FROM enterprise_alerts a
                JOIN enterprise_assessments s
                  ON s.tenant_id=a.tenant_id AND s.assessment_id=a.assessment_id
                WHERE a.tenant_id=? AND a.alert_id=?
                """,
                (context.tenant_id, case_alert_id),
            ).fetchone()
            if local_case is None or local_case["status"] not in {"triaged", "investigating"}:
                raise ValueError("queries must be linked to a local triaged or investigating alert")
            if not self._case_contains_intelligence_reference(
                connection,
                tenant_id=context.tenant_id,
                event_id=local_case["event_id"],
                findings_json=local_case["findings_json"],
                entity_type=entity_type,
                opaque_reference=opaque_reference,
            ):
                raise ValueError(
                    "opaque_reference must match an entity in the local case's pseudonymous graph evidence"
                )
            rows = connection.execute(
                """
                SELECT i.pattern_code, COUNT(DISTINCT i.contributor_tenant_id) AS source_count
                FROM enterprise_shared_intelligence i
                JOIN enterprise_intelligence_memberships m
                  ON m.consortium_id=i.consortium_id
                 AND m.tenant_id=i.contributor_tenant_id
                WHERE i.consortium_id=?
                  AND i.entity_type=?
                  AND i.reference_digest=?
                  AND i.status='active'
                  AND i.expires_at>?
                  AND i.contributor_tenant_id<>?
                  AND m.status='active'
                  AND i.agreement_version=m.agreement_version
                GROUP BY i.pattern_code
                HAVING COUNT(DISTINCT i.contributor_tenant_id)>=?
                ORDER BY i.pattern_code
                """,
                (
                    consortium_id, entity_type.value, digest, _utc_now(),
                    context.tenant_id, consortium["minimum_independent_sources"],
                ),
            ).fetchall()
            codes = [row["pattern_code"] for row in rows]
            matched = bool(codes)
            now = _utc_now()
            self._intelligence_audit(
                connection, tenant_id=context.tenant_id, actor_id=context.actor_id,
                action="INTELLIGENCE_QUERY_EXECUTED",
                entity_ref=case_alert_id,
                details={
                    "consortium_id": consortium_id,
                    "entity_type": entity_type.value,
                    "purpose": purpose.value,
                    "matched": matched,
                    "pattern_count_returned": len(codes),
                },
                occurred_at=now,
            )
            connection.commit()
            return {
                "matched": matched,
                "pattern_codes": codes,
                "pattern_severities": {
                    code: INTELLIGENCE_PATTERN_SEVERITY[code] for code in codes
                },
                "corroboration": "multiple_independent_member_institutions" if matched else "no_corroborated_indicator",
                "minimum_independent_sources": consortium["minimum_independent_sources"],
                "purpose": purpose.value,
                "case_alert_id": case_alert_id,
                "decision_boundary": (
                    "A corroborated consortium pattern is an investigative lead only. "
                    "No member identity, source alert, raw reference, amount, or customer data is disclosed."
                ),
            }
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def list_events(self, tenant_id: str, *, limit: int = 100, offset: int = 0) -> dict[str, Any]:
        connection = self.connect()
        try:
            rows = connection.execute(
                """
                SELECT event_id, event_type, occurred_at, received_at, source,
                       subject_ref, correlation_id, attributes_json
                FROM enterprise_events
                WHERE tenant_id=?
                ORDER BY occurred_at DESC, event_id
                LIMIT ? OFFSET ?
                """,
                (tenant_id, limit, offset),
            ).fetchall()
            count = connection.execute(
                "SELECT COUNT(*) FROM enterprise_events WHERE tenant_id=?",
                (tenant_id,),
            ).fetchone()[0]
            return {"items": [self._event_row(row) for row in rows], "count": count}
        finally:
            connection.close()

    def list_audit_events(self, tenant_id: str, *, limit: int = 100, offset: int = 0) -> dict[str, Any]:
        """List only the authenticated tenant's audit entries; no cross-tenant data."""
        connection = self.connect()
        try:
            rows = connection.execute(
                """
                SELECT audit_id, actor_id, action, entity_ref, occurred_at, details_json
                FROM enterprise_tenant_audit
                WHERE tenant_id=?
                ORDER BY occurred_at DESC, audit_id DESC
                LIMIT ? OFFSET ?
                """,
                (tenant_id, limit, offset),
            ).fetchall()
            count = connection.execute(
                "SELECT COUNT(*) FROM enterprise_tenant_audit WHERE tenant_id=?",
                (tenant_id,),
            ).fetchone()[0]
            items = []
            for row in rows:
                item = dict(row)
                item["details"] = json.loads(item.pop("details_json"))
                items.append(item)
            return {"items": items, "count": count}
        finally:
            connection.close()

    def network_overview(self, tenant_id: str) -> dict[str, Any]:
        connection = self.connect()
        try:
            node_count = connection.execute(
                "SELECT COUNT(*) FROM enterprise_graph_nodes WHERE tenant_id=?",
                (tenant_id,),
            ).fetchone()[0]
            edge_count = connection.execute(
                "SELECT COUNT(*) FROM enterprise_graph_edges WHERE tenant_id=?",
                (tenant_id,),
            ).fetchone()[0]
            assessment_rows = connection.execute(
                """
                SELECT findings_json FROM enterprise_assessments
                WHERE tenant_id=? AND module_key='network'
                """,
                (tenant_id,),
            ).fetchall()
            pattern_counts: dict[str, int] = {}
            finding_count = 0
            for row in assessment_rows:
                for finding in json.loads(row["findings_json"]):
                    code = finding.get("code", "UNKNOWN")
                    pattern_counts[code] = pattern_counts.get(code, 0) + 1
                    finding_count += 1
            open_alerts = connection.execute(
                """
                SELECT COUNT(*) FROM enterprise_alerts a
                JOIN enterprise_assessments s
                  ON s.tenant_id=a.tenant_id AND s.assessment_id=a.assessment_id
                WHERE a.tenant_id=? AND s.module_key='network' AND a.status='new'
                """,
                (tenant_id,),
            ).fetchone()[0]
            latest = connection.execute(
                """
                SELECT MAX(occurred_at) FROM enterprise_graph_edges WHERE tenant_id=?
                """,
                (tenant_id,),
            ).fetchone()[0]
            return {
                "tenant_id": tenant_id,
                "graph_status": "active" if edge_count else "awaiting_relationship_data",
                "node_count": node_count,
                "relationship_count": edge_count,
                "network_assessment_count": len(assessment_rows),
                "finding_count": finding_count,
                "open_network_alerts": open_alerts,
                "pattern_counts": pattern_counts,
                "latest_relationship_at": latest,
                "reference_policy": "Graph node references are tenant-scoped SHA-256 pseudonyms; raw reference tokens are not stored in graph tables.",
                "decision_boundary": "Network patterns are investigative leads requiring human review, not determinations of fraud.",
            }
        finally:
            connection.close()

    def list_network_relationships(
        self,
        tenant_id: str,
        *,
        limit: int = 100,
        offset: int = 0,
        relationship_type: str | None = None,
    ) -> dict[str, Any]:
        connection = self.connect()
        try:
            if relationship_type:
                rows = connection.execute(
                    """
                    SELECT edge_id, event_id, source_node_id, source_type,
                           target_node_id, target_type, relationship_type,
                           occurred_at, amount_minor, currency
                    FROM enterprise_graph_edges
                    WHERE tenant_id=? AND relationship_type=?
                    ORDER BY occurred_at DESC, edge_id
                    LIMIT ? OFFSET ?
                    """,
                    (tenant_id, relationship_type, limit, offset),
                ).fetchall()
                count = connection.execute(
                    """
                    SELECT COUNT(*) FROM enterprise_graph_edges
                    WHERE tenant_id=? AND relationship_type=?
                    """,
                    (tenant_id, relationship_type),
                ).fetchone()[0]
            else:
                rows = connection.execute(
                    """
                    SELECT edge_id, event_id, source_node_id, source_type,
                           target_node_id, target_type, relationship_type,
                           occurred_at, amount_minor, currency
                    FROM enterprise_graph_edges
                    WHERE tenant_id=?
                    ORDER BY occurred_at DESC, edge_id
                    LIMIT ? OFFSET ?
                    """,
                    (tenant_id, limit, offset),
                ).fetchall()
                count = connection.execute(
                    "SELECT COUNT(*) FROM enterprise_graph_edges WHERE tenant_id=?",
                    (tenant_id,),
                ).fetchone()[0]
            return {"items": [dict(row) for row in rows], "count": count}
        finally:
            connection.close()

    def get_network_entity(self, tenant_id: str, node_id: str) -> dict[str, Any] | None:
        connection = self.connect()
        try:
            node = connection.execute(
                """
                SELECT node_id, node_type, first_seen, last_seen
                FROM enterprise_graph_nodes
                WHERE tenant_id=? AND node_id=?
                """,
                (tenant_id, node_id),
            ).fetchone()
            if node is None:
                return None
            rows = connection.execute(
                """
                SELECT edge_id, event_id, source_node_id, source_type,
                       target_node_id, target_type, relationship_type, occurred_at
                FROM enterprise_graph_edges
                WHERE tenant_id=? AND (source_node_id=? OR target_node_id=?)
                ORDER BY occurred_at DESC, edge_id
                LIMIT 250
                """,
                (tenant_id, node_id, node_id),
            ).fetchall()
            relationships = []
            for row in rows:
                item = dict(row)
                item["direction"] = (
                    "outgoing" if item["source_node_id"] == node_id else "incoming"
                )
                item["related_node_id"] = (
                    item["target_node_id"] if item["source_node_id"] == node_id
                    else item["source_node_id"]
                )
                item["related_node_type"] = (
                    item["target_type"] if item["source_node_id"] == node_id
                    else item["source_type"]
                )
                relationships.append(item)
            return {
                **dict(node),
                "degree": len(rows),
                "relationships": relationships,
                "reference_semantics": "Pseudonymous, tenant-scoped graph identifier; not a customer identifier.",
            }
        finally:
            connection.close()

    def get_event(self, tenant_id: str, event_id: str) -> dict[str, Any] | None:
        connection = self.connect()
        try:
            row = connection.execute(
                """
                SELECT event_id, event_type, occurred_at, received_at, source,
                       subject_ref, correlation_id, attributes_json
                FROM enterprise_events
                WHERE tenant_id=? AND event_id=?
                """,
                (tenant_id, event_id),
            ).fetchone()
            return self._event_row(row) if row else None
        finally:
            connection.close()


tenant_store = TenantDataStore()
tenant_store.initialize()
