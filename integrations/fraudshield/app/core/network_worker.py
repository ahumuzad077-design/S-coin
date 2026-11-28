from __future__ import annotations

import asyncio
import json
import logging
import sqlite3
import threading
from uuid import uuid4
from datetime import datetime, timedelta, timezone
from typing import Any

from app.core.events import EventInput, bind_event_to_tenant
from app.core.tenant_store import TenantDataStore
from app.core.tenancy import Role, TenantContext
from app.modules.network import NetworkGraphModule, extract_relationships


_schema_lock = threading.Lock()
_initialised_databases: set[str] = set()
_logger = logging.getLogger(__name__)

MAX_AUTOMATIC_ATTEMPTS = 3
AUTO_RETRY_BACKOFF_SECONDS = (1, 5)
STALE_PROCESSING_MINUTES = 2
NETWORK_JOB_LEASE_SECONDS = 300


def _retry_at(attempts: int, now: datetime) -> str | None:
    """Return a bounded retry time, or None when the automatic retry budget is spent."""
    if attempts >= MAX_AUTOMATIC_ATTEMPTS:
        return None
    delay_index = min(max(attempts - 1, 0), len(AUTO_RETRY_BACKOFF_SECONDS) - 1)
    return (now + timedelta(seconds=AUTO_RETRY_BACKOFF_SECONDS[delay_index])).isoformat()


def is_onboarded_bank(store: TenantDataStore, tenant_id: str) -> bool:
    """Identify bank tenants admitted to sandbox/approved onboarding stages."""
    connection = store.connect()
    try:
        try:
            row = connection.execute(
                "SELECT 1 FROM enterprise_bank_profiles "
                "WHERE tenant_id=? AND onboarding_status IN ('sandbox', 'approved')",
                (tenant_id,),
            ).fetchone()
        except sqlite3.OperationalError as exc:
            # A not-yet-created onboarding schema is expected for older tenants.
            # Database-busy, I/O and corruption errors must propagate, not silently
            # route an onboarded request back through the slower synchronous path.
            if "no such table: enterprise_bank_profiles" in str(exc).lower():
                return False
            raise
        return row is not None
    finally:
        connection.close()


def ensure_network_outbox(store: TenantDataStore) -> None:
    """Initialise the durable queue once per database, outside the request path."""
    if store.is_postgres:
        # PostgreSQL tables and indexes are created only by numbered migrations.
        return
    database_path = store.database_path
    if database_path in _initialised_databases:
        return
    with _schema_lock:
        if database_path in _initialised_databases:
            return
        connection = store.connect()
        try:
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS enterprise_network_outbox (
                    tenant_id TEXT NOT NULL,
                    event_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending', 'processing', 'completed', 'failed')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    last_error TEXT,
                    manual_retry_count INTEGER NOT NULL DEFAULT 0,
                    last_requeued_at TEXT,
                    last_requeued_by TEXT,
                    next_attempt_at TEXT,
                    lease_token TEXT,
                    lease_expires_at TEXT,
                    PRIMARY KEY(tenant_id, event_id)
                );
                CREATE INDEX IF NOT EXISTS idx_network_outbox_pending
                    ON enterprise_network_outbox(status, created_at);
                """
            )
            # Additive migration for databases created before operator retry metadata.
            columns = {
                row["name"]
                for row in connection.execute(
                    "PRAGMA table_info(enterprise_network_outbox)"
                ).fetchall()
            }
            if "manual_retry_count" not in columns:
                connection.execute(
                    "ALTER TABLE enterprise_network_outbox "
                    "ADD COLUMN manual_retry_count INTEGER NOT NULL DEFAULT 0"
                )
            if "last_requeued_at" not in columns:
                connection.execute(
                    "ALTER TABLE enterprise_network_outbox ADD COLUMN last_requeued_at TEXT"
                )
            if "last_requeued_by" not in columns:
                connection.execute(
                    "ALTER TABLE enterprise_network_outbox ADD COLUMN last_requeued_by TEXT"
                )
            if "next_attempt_at" not in columns:
                connection.execute(
                    "ALTER TABLE enterprise_network_outbox ADD COLUMN next_attempt_at TEXT"
                )
            if "lease_token" not in columns:
                connection.execute(
                    "ALTER TABLE enterprise_network_outbox ADD COLUMN lease_token TEXT"
                )
            if "lease_expires_at" not in columns:
                connection.execute(
                    "ALTER TABLE enterprise_network_outbox ADD COLUMN lease_expires_at TEXT"
                )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_network_outbox_due
                    ON enterprise_network_outbox(status, next_attempt_at, created_at)
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_network_outbox_lease
                    ON enterprise_network_outbox(status, lease_expires_at)
                """
            )

            # Recover only expired leases. The token fences an older worker from
            # committing results after another worker has reclaimed the job.
            now = datetime.now(timezone.utc)
            stale = (now - timedelta(minutes=STALE_PROCESSING_MINUTES)).isoformat()
            connection.execute(
                """
                UPDATE enterprise_network_outbox
                SET status=CASE WHEN attempts>=? THEN 'failed' ELSE 'pending' END,
                    updated_at=?,
                    last_error=COALESCE(last_error, 'WorkerInterrupted'),
                    next_attempt_at=NULL,
                    lease_token=NULL,
                    lease_expires_at=NULL
                WHERE status='processing'
                  AND (
                    (lease_expires_at IS NOT NULL AND lease_expires_at<=?)
                    OR (lease_expires_at IS NULL AND updated_at<?)
                  )
                """,
                (MAX_AUTOMATIC_ATTEMPTS, now.isoformat(), now.isoformat(), stale),
            )
            connection.commit()
            _initialised_databases.add(database_path)
        finally:
            connection.close()


def enqueue_network_analysis(
    store: TenantDataStore,
    tenant_id: str,
    event_id: str,
) -> None:
    ensure_network_outbox(store)
    now = datetime.now(timezone.utc).isoformat()
    connection = store.connect()
    try:
        connection.execute(
            """
            INSERT INTO enterprise_network_outbox(
                tenant_id, event_id, status, attempts, created_at, updated_at
            ) VALUES(?, ?, 'pending', 0, ?, ?)
            ON CONFLICT(tenant_id, event_id) DO NOTHING
            """,
            (tenant_id, event_id, now, now),
        )
        connection.commit()
    finally:
        connection.close()


def process_one_network_job(store: TenantDataStore) -> bool:
    ensure_network_outbox(store)
    connection = store.connect()
    claimed: dict[str, Any] | None = None
    try:
        connection.execute("BEGIN IMMEDIATE")
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        stale_processing = (
            now_dt - timedelta(minutes=STALE_PROCESSING_MINUTES)
        ).isoformat()
        # Recover expired leases in the claim transaction as well as at startup,
        # so already-running worker processes can reclaim abandoned jobs.
        connection.execute(
            """
            UPDATE enterprise_network_outbox
            SET status=CASE WHEN attempts>=? THEN 'failed' ELSE 'pending' END,
                updated_at=?,
                last_error=COALESCE(last_error, 'WorkerInterrupted'),
                next_attempt_at=NULL,
                lease_token=NULL,
                lease_expires_at=NULL
            WHERE status='processing'
              AND (
                (lease_expires_at IS NOT NULL AND lease_expires_at<=?)
                OR (lease_expires_at IS NULL AND updated_at<?)
              )
            """,
            (MAX_AUTOMATIC_ATTEMPTS, now, now, stale_processing),
        )
        row = connection.execute(
            """
            SELECT tenant_id, event_id, attempts
            FROM enterprise_network_outbox
            WHERE status='pending' AND attempts<?
              AND (next_attempt_at IS NULL OR next_attempt_at<=?)
            ORDER BY COALESCE(next_attempt_at, created_at), created_at
            LIMIT 1
            """,
            (MAX_AUTOMATIC_ATTEMPTS, now),
        ).fetchone()
        if row is None:
            connection.rollback()
            return False
        claimed = dict(row)
        claimed["lease_token"] = str(uuid4())
        claimed_at = datetime.now(timezone.utc)
        lease_expires_at = (
            claimed_at + timedelta(seconds=NETWORK_JOB_LEASE_SECONDS)
        ).isoformat()
        connection.execute(
            """
            UPDATE enterprise_network_outbox
            SET status='processing', attempts=attempts+1, updated_at=?,
                next_attempt_at=NULL, lease_token=?, lease_expires_at=?
            WHERE tenant_id=? AND event_id=? AND status='pending'
            """,
            (
                claimed_at.isoformat(), claimed["lease_token"], lease_expires_at,
                claimed["tenant_id"], claimed["event_id"],
            ),
        )
        connection.commit()
    finally:
        connection.close()

    tenant_id = str(claimed["tenant_id"])
    event_id = str(claimed["event_id"])
    try:
        read_connection = store.connect()
        try:
            row = read_connection.execute(
                """
                SELECT event_id, event_type, occurred_at, source, subject_ref,
                       correlation_id, attributes_json
                FROM enterprise_events WHERE tenant_id=? AND event_id=?
                """,
                (tenant_id, event_id),
            ).fetchone()
            network_enabled = read_connection.execute(
                """
                SELECT 1 FROM enterprise_tenant_modules
                WHERE tenant_id=? AND module_key='network' AND enabled=1
                """,
                (tenant_id,),
            ).fetchone() is not None
            if row is None:
                raise ValueError("event_record_missing")
            event = EventInput.model_validate({
                "event_id": row["event_id"],
                "event_type": row["event_type"],
                "occurred_at": row["occurred_at"],
                "source": row["source"],
                "subject_ref": row["subject_ref"],
                "correlation_id": row["correlation_id"],
                "attributes": json.loads(row["attributes_json"]),
            })
        finally:
            read_connection.close()

        context = TenantContext(
            tenant_id=tenant_id,
            actor_id="fraudshield-network-worker",
            roles=frozenset({Role.ANALYST}),
            auth_method="internal-network-analysis-worker",
        )
        bound_event = bind_event_to_tenant(event, context=context)
        relationships = extract_relationships(bound_event) if network_enabled else ()
        write_connection = store.connect()
        try:
            write_connection.execute("BEGIN IMMEDIATE")
            lease = write_connection.execute(
                """
                SELECT status, lease_token
                FROM enterprise_network_outbox
                WHERE tenant_id=? AND event_id=?
                """,
                (tenant_id, event_id),
            ).fetchone()
            if (
                lease is None
                or lease["status"] != "processing"
                or lease["lease_token"] != claimed["lease_token"]
            ):
                write_connection.rollback()
                return True

            for relationship in relationships:
                for node_id, node_type in (
                    (relationship.source_node_id, relationship.source_type),
                    (relationship.target_node_id, relationship.target_type),
                ):
                    write_connection.execute(
                        """
                        INSERT INTO enterprise_graph_nodes(
                            tenant_id, node_id, node_type, first_seen, last_seen
                        ) VALUES(?, ?, ?, ?, ?)
                        ON CONFLICT(tenant_id, node_id) DO UPDATE SET
                            first_seen=MIN(first_seen, excluded.first_seen),
                            last_seen=MAX(last_seen, excluded.last_seen)
                        """,
                        (
                            tenant_id, node_id, node_type,
                            event.occurred_at.isoformat(), event.occurred_at.isoformat(),
                        ),
                    )
                amount_minor = event.attributes.get("amount_minor")
                currency = event.attributes.get("currency")
                if type(amount_minor) is not int or amount_minor < 0:
                    amount_minor = None
                if not isinstance(currency, str) or len(currency) != 3 or not currency.isalpha():
                    currency = None
                write_connection.execute(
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
                        tenant_id, str(uuid4()), event_id,
                        relationship.source_node_id, relationship.source_type,
                        relationship.target_node_id, relationship.target_type,
                        relationship.relationship_type, event.occurred_at.isoformat(),
                        amount_minor if relationship.relationship_type == "TRANSFER_TO" else None,
                        currency if relationship.relationship_type == "TRANSFER_TO" else None,
                    ),
                )

            if relationships:
                window_start = (
                    event.occurred_at.astimezone(timezone.utc) - timedelta(days=30)
                ).isoformat()
                edges = write_connection.execute(
                    """
                    SELECT event_id, source_node_id, source_type, target_node_id,
                           target_type, relationship_type, occurred_at, amount_minor, currency
                    FROM enterprise_graph_edges
                    WHERE tenant_id=? AND occurred_at>=?
                    ORDER BY occurred_at DESC LIMIT 10000
                    """,
                    (tenant_id, window_start),
                ).fetchall()
                result = NetworkGraphModule().analyse(
                    bound_event, [dict(edge) for edge in edges], context=context
                )
                store._insert_detection(
                    write_connection,
                    tenant_id=tenant_id,
                    event_id=event_id,
                    detection=result,
                    created_at=datetime.now(timezone.utc).isoformat(),
                    actor_id=context.actor_id,
                )

            completion = write_connection.execute(
                """
                UPDATE enterprise_network_outbox
                SET status='completed', updated_at=?, last_error=NULL, next_attempt_at=NULL,
                    lease_token=NULL, lease_expires_at=NULL
                WHERE tenant_id=? AND event_id=? AND status='processing' AND lease_token=?
                """,
                (
                    datetime.now(timezone.utc).isoformat(), tenant_id, event_id,
                    claimed["lease_token"],
                ),
            )
            if completion.rowcount != 1:
                write_connection.rollback()
                return True
            write_connection.commit()
        except Exception:
            if write_connection.in_transaction:
                write_connection.rollback()
            raise
        finally:
            write_connection.close()
    except Exception as exc:
        failure_connection = store.connect()
        try:
            attempts = int(claimed["attempts"]) + 1
            failed_at = datetime.now(timezone.utc)
            status = "failed" if attempts >= MAX_AUTOMATIC_ATTEMPTS else "pending"
            next_attempt_at = _retry_at(attempts, failed_at)
            failure_connection.execute(
                """
                UPDATE enterprise_network_outbox
                SET status=?, updated_at=?, last_error=?, next_attempt_at=?,
                    lease_token=NULL, lease_expires_at=NULL
                WHERE tenant_id=? AND event_id=? AND status='processing' AND lease_token=?
                """,
                (
                    status, failed_at.isoformat(), type(exc).__name__, next_attempt_at,
                    tenant_id, event_id, claimed["lease_token"],
                ),
            )
            failure_connection.commit()
        finally:
            failure_connection.close()
    return True


async def run_network_worker(store: TenantDataStore) -> None:
    ensure_network_outbox(store)
    while True:
        try:
            processed = await asyncio.to_thread(process_one_network_job, store)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Transient lock or I/O failures must not terminate the worker task.
            # Log only the exception type; do not include tenant/event payloads.
            _logger.warning(
                "Network analysis worker iteration failed (%s); retrying",
                type(exc).__name__,
            )
            await asyncio.sleep(0.5)
            continue
        if not processed:
            await asyncio.sleep(0.1)
