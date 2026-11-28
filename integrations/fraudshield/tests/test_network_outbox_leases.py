from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import json
import threading
from uuid import uuid4

from app.core.network_worker import ensure_network_outbox, process_one_network_job
from app.core.tenant_store import TenantDataStore
import app.core.network_worker as network_worker


def _new_store(tmp_path) -> TenantDataStore:
    store = TenantDataStore(tmp_path / "fraudshield-outbox-lease.db")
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
                "outbox-retry-tenant", event_id, "banking.transaction", now, now,
                "bank.core.adapter1", "subject-ref-0001", None, json.dumps({}),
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


def _outbox_row(store: TenantDataStore, event_id: str):
    connection = store.connect()
    try:
        return connection.execute(
            """
            SELECT status, attempts, lease_token, lease_expires_at, last_error
            FROM enterprise_network_outbox
            WHERE tenant_id=? AND event_id=?
            """,
            ("outbox-retry-tenant", event_id),
        ).fetchone()
    finally:
        connection.close()


def test_expired_worker_lease_can_be_reclaimed_but_old_worker_cannot_commit(
    tmp_path, monkeypatch
):
    store = _new_store(tmp_path)
    event_id = _insert_event_and_job(store)
    first_worker_started = threading.Event()
    release_first_worker = threading.Event()
    call_lock = threading.Lock()
    call_count = 0

    def controlled_extract(_event):
        nonlocal call_count
        with call_lock:
            call_count += 1
            current_call = call_count
        if current_call == 1:
            first_worker_started.set()
            assert release_first_worker.wait(timeout=5)
        return ()

    monkeypatch.setattr(network_worker, "extract_relationships", controlled_extract)

    with ThreadPoolExecutor(max_workers=2) as executor:
        stale_worker = executor.submit(process_one_network_job, store)
        assert first_worker_started.wait(timeout=5)

        claimed = _outbox_row(store, event_id)
        assert claimed["status"] == "processing"
        assert claimed["lease_token"]

        # Simulate the first worker's lease expiring while it is still computing.
        expired = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        connection = store.connect()
        try:
            connection.execute(
                """
                UPDATE enterprise_network_outbox
                SET lease_expires_at=?
                WHERE tenant_id=? AND event_id=?
                """,
                (expired, "outbox-retry-tenant", event_id),
            )
            connection.commit()
        finally:
            connection.close()

        # A second already-running worker can reclaim the expired job without
        # requiring its process-level schema initialisation to run again.
        assert process_one_network_job(store) is True
        completed = _outbox_row(store, event_id)
        assert completed["status"] == "completed"
        assert completed["attempts"] == 2
        assert completed["lease_token"] is None
        assert completed["lease_expires_at"] is None

        # The original worker resumes with its obsolete token. It must not
        # change the completed row or write stale graph results.
        release_first_worker.set()
        assert stale_worker.result(timeout=5) is True

    final = _outbox_row(store, event_id)
    assert final["status"] == "completed"
    assert final["attempts"] == 2
    assert final["lease_token"] is None
    assert final["lease_expires_at"] is None
    assert call_count == 2
