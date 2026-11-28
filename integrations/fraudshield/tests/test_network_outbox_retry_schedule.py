from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from app.core.network_worker import ensure_network_outbox, process_one_network_job
from app.core.tenant_store import TenantDataStore
import app.core.network_worker as network_worker


def _new_store(tmp_path) -> TenantDataStore:
    store = TenantDataStore(tmp_path / "fraudshield-outbox.db")
    store.initialize()
    store.create_tenant("outbox-retry-tenant", "Outbox Retry Tenant")
    ensure_network_outbox(store)
    return store


def _insert_event_and_job(store: TenantDataStore) -> str:
    event_id = str(uuid4())
    now = datetime.now(timezone.utc).isoformat()
    connection = store.connect()
    try:
        connection.execute(
            """
            INSERT INTO enterprise_events(
                tenant_id, event_id, event_type, occurred_at, received_at,
                source, subject_ref, correlation_id, attributes_json, payload_hash
            ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "outbox-retry-tenant",
                event_id,
                "banking.transaction",
                now,
                now,
                "bank.core.adapter1",
                "subject-ref-0001",
                None,
                json.dumps({}),
                "synthetic-payload-hash",
            ),
        )
        connection.execute(
            """
            INSERT INTO enterprise_network_outbox(
                tenant_id, event_id, status, attempts, created_at, updated_at
            ) VALUES(?, ?, 'pending', 0, ?, ?)
            """,
            ("outbox-retry-tenant", event_id, now, now),
        )
        connection.commit()
    finally:
        connection.close()
    return event_id


def _get_job(store: TenantDataStore, event_id: str):
    connection = store.connect()
    try:
        return connection.execute(
            """
            SELECT status, attempts, next_attempt_at, last_error
            FROM enterprise_network_outbox
            WHERE tenant_id=? AND event_id=?
            """,
            ("outbox-retry-tenant", event_id),
        ).fetchone()
    finally:
        connection.close()


def _make_due(store: TenantDataStore, event_id: str) -> None:
    due = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
    connection = store.connect()
    try:
        connection.execute(
            """
            UPDATE enterprise_network_outbox
            SET next_attempt_at=?
            WHERE tenant_id=? AND event_id=?
            """,
            (due, "outbox-retry-tenant", event_id),
        )
        connection.commit()
    finally:
        connection.close()


def test_worker_uses_bounded_backoff_and_marks_exhausted_jobs_failed(tmp_path, monkeypatch):
    store = _new_store(tmp_path)
    event_id = _insert_event_and_job(store)

    # Use long delays so this test remains deterministic and never sleeps.
    monkeypatch.setattr(network_worker, "AUTO_RETRY_BACKOFF_SECONDS", (30, 60))

    def fail_analysis(_event):
        raise RuntimeError("synthetic worker failure")

    monkeypatch.setattr(network_worker, "extract_relationships", fail_analysis)

    assert process_one_network_job(store) is True
    first = _get_job(store, event_id)
    assert first["status"] == "pending"
    assert first["attempts"] == 1
    assert first["last_error"] == "RuntimeError"
    first_retry_at = datetime.fromisoformat(first["next_attempt_at"])
    assert first_retry_at > datetime.now(timezone.utc) + timedelta(seconds=20)

    # A retry is not claimed before its scheduled time.
    assert process_one_network_job(store) is False

    _make_due(store, event_id)
    assert process_one_network_job(store) is True
    second = _get_job(store, event_id)
    assert second["status"] == "pending"
    assert second["attempts"] == 2
    second_retry_at = datetime.fromisoformat(second["next_attempt_at"])
    assert second_retry_at > datetime.now(timezone.utc) + timedelta(seconds=50)

    _make_due(store, event_id)
    assert process_one_network_job(store) is True
    final = _get_job(store, event_id)
    assert final["status"] == "failed"
    assert final["attempts"] == 3
    assert final["next_attempt_at"] is None
    assert final["last_error"] == "RuntimeError"


def test_outbox_migration_recovers_interrupted_jobs_without_orphaning_exhausted_attempts(
    tmp_path,
):
    store = TenantDataStore(tmp_path / "legacy-outbox.db")
    store.initialize()
    now = datetime.now(timezone.utc)
    stale = (now - timedelta(minutes=5)).isoformat()
    connection = store.connect()
    try:
        # Simulate the schema before next_attempt_at was introduced.
        connection.executescript(
            """
            CREATE TABLE enterprise_network_outbox (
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
                PRIMARY KEY(tenant_id, event_id)
            );
            """
        )
        connection.executemany(
            """
            INSERT INTO enterprise_network_outbox(
                tenant_id, event_id, status, attempts, created_at, updated_at
            ) VALUES(?, ?, 'processing', ?, ?, ?)
            """,
            [
                ("legacy-tenant", "interrupted-retryable", 2, stale, stale),
                ("legacy-tenant", "interrupted-exhausted", 3, stale, stale),
            ],
        )
        connection.commit()
    finally:
        connection.close()

    ensure_network_outbox(store)

    connection = store.connect()
    try:
        rows = {
            row["event_id"]: row
            for row in connection.execute(
                """
                SELECT event_id, status, attempts, last_error, next_attempt_at
                FROM enterprise_network_outbox
                WHERE tenant_id='legacy-tenant'
                """
            ).fetchall()
        }
    finally:
        connection.close()

    assert rows["interrupted-retryable"]["status"] == "pending"
    assert rows["interrupted-retryable"]["attempts"] == 2
    assert rows["interrupted-retryable"]["last_error"] == "WorkerInterrupted"
    assert rows["interrupted-retryable"]["next_attempt_at"] is None

    assert rows["interrupted-exhausted"]["status"] == "failed"
    assert rows["interrupted-exhausted"]["attempts"] == 3
    assert rows["interrupted-exhausted"]["last_error"] == "WorkerInterrupted"
    assert rows["interrupted-exhausted"]["next_attempt_at"] is None
