from __future__ import annotations

import os
from uuid import uuid4

import psycopg
import pytest

from scripts.migrate_postgres import apply_migrations


POSTGRES_URL = os.getenv("FRAUDSHIELD_TEST_POSTGRES_URL")
pytestmark = pytest.mark.skipif(
    not POSTGRES_URL,
    reason="FRAUDSHIELD_TEST_POSTGRES_URL is not configured",
)


def test_postgres_tenant_schema_migration_is_complete_and_idempotent():
    assert POSTGRES_URL is not None
    apply_migrations(POSTGRES_URL)
    assert apply_migrations(POSTGRES_URL) == []

    expected_tables = {
        "enterprise_tenants",
        "enterprise_api_credentials",
        "enterprise_events",
        "enterprise_graph_nodes",
        "enterprise_graph_edges",
        "enterprise_tenant_modules",
        "enterprise_assessments",
        "enterprise_alerts",
        "enterprise_case_notes",
        "enterprise_alert_status_history",
        "enterprise_intelligence_consortia",
        "enterprise_intelligence_memberships",
        "enterprise_shared_intelligence",
        "enterprise_phishing_protected_domains",
        "enterprise_tenant_audit",
        "enterprise_network_outbox",
        "enterprise_integration_connectors",
        "enterprise_gateway_nonces",
        "enterprise_gateway_usage",
        "enterprise_gateway_tenant_limits",
        "enterprise_gateway_connector_security",
        "enterprise_bank_profiles",
        "enterprise_bank_integrations",
        "enterprise_bank_documents",
        "enterprise_bank_public_submission_events",
    }
    expected_indexes = {
        "idx_enterprise_credentials_tenant",
        "idx_enterprise_events_tenant_time",
        "idx_graph_nodes_tenant_type",
        "idx_graph_edges_tenant_source_time",
        "idx_graph_edges_tenant_target_time",
        "idx_enterprise_alerts_tenant_status",
        "idx_case_notes_alert_time",
        "idx_alert_status_history_alert_time",
        "idx_intel_membership_tenant_status",
        "idx_shared_intel_lookup",
        "idx_shared_intel_contributor",
        "idx_phishing_domains_tenant",
        "idx_enterprise_audit_tenant_time",
        "idx_network_outbox_pending",
        "idx_network_outbox_due",
        "idx_network_outbox_lease",
        "idx_gateway_connectors_tenant_status",
        "idx_gateway_nonces_received",
        "idx_gateway_usage_updated",
        "idx_gateway_connector_security_expiry",
        "idx_bank_profiles_status",
        "idx_bank_integrations_integration_id",
        "idx_bank_documents_tenant_time",
        "idx_bank_public_submission_digest_time",
        "idx_bank_public_submission_time",
    }

    connection = psycopg.connect(POSTGRES_URL, autocommit=True)
    tenant_id = f"migration-test-{uuid4().hex}"
    event_id = f"rollback-{uuid4().hex}"
    try:
        migration_versions = {
            row[0] for row in connection.execute(
                "SELECT version FROM fraudshield_schema_migrations"
            ).fetchall()
        }
        assert {1, 2, 3, 4}.issubset(migration_versions)

        tables = {
            row[0]
            for row in connection.execute(
                """
                SELECT table_name
                FROM information_schema.tables
                WHERE table_schema='public'
                """
            ).fetchall()
        }
        indexes = {
            row[0]
            for row in connection.execute(
                """
                SELECT indexname
                FROM pg_indexes
                WHERE schemaname='public'
                """
            ).fetchall()
        }
        assert expected_tables.issubset(tables)
        assert expected_indexes.issubset(indexes)
        bank_columns = {
            table_name: {
                row[0]
                for row in connection.execute(
                    """
                    SELECT column_name
                    FROM information_schema.columns
                    WHERE table_schema='public' AND table_name=%s
                    """,
                    (table_name,),
                ).fetchall()
            }
            for table_name in (
                "enterprise_api_credentials",
                "enterprise_bank_profiles",
                "enterprise_bank_integrations",
                "enterprise_bank_documents",
                "enterprise_bank_public_submission_events",
            )
        }
        assert {"environment"}.issubset(bank_columns["enterprise_api_credentials"])
        assert {
            "core_banking_version", "connection_type", "iso8583_version", "iso8583_profile"
        }.issubset(bank_columns["enterprise_bank_profiles"])
        assert {
            "integration_id", "core_banking_version", "iso8583_version", "iso8583_profile"
        }.issubset(bank_columns["enterprise_bank_integrations"])
        assert {
            "document_id", "tenant_id", "kind", "filename", "content_type", "sha256",
            "byte_size", "content", "uploaded_by", "created_at",
        }.issubset(bank_columns["enterprise_bank_documents"])
        assert {"event_id", "ip_digest", "occurred_at"}.issubset(
            bank_columns["enterprise_bank_public_submission_events"]
        )
        expiry_columns = {
            row[0]
            for row in connection.execute(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema='public'
                  AND table_name='enterprise_gateway_connector_security'
                """
            ).fetchall()
        }
        assert {
            "connector_id", "tenant_id", "expires_at",
            "created_by", "updated_by", "updated_at",
            "active_secret_version", "active_secret_fingerprint",
            "active_secret_issued_at", "next_secret_version",
            "next_secret_fingerprint", "rotation_started_at",
            "rotation_expires_at", "last_secret_rotated_at",
        }.issubset(expiry_columns)

        amount_type = connection.execute(
            """
            SELECT data_type
            FROM information_schema.columns
            WHERE table_schema='public'
              AND table_name='enterprise_graph_edges'
              AND column_name='amount_minor'
            """
        ).fetchone()
        assert amount_type == ("bigint",)

        connection.execute(
            """
            INSERT INTO enterprise_tenants(tenant_id, display_name, created_at)
            VALUES (%s, %s, %s)
            """,
            (tenant_id, "PostgreSQL migration test", "2026-01-01T00:00:00+00:00"),
        )

        # The accepted event and its outbox job must be committed or rolled back
        # together because the future PostgreSQL runtime will use this same DB.
        with pytest.raises(RuntimeError, match="rollback test"):
            with connection.transaction():
                connection.execute(
                    """
                    INSERT INTO enterprise_events(
                        tenant_id, event_id, event_type, occurred_at, received_at,
                        source, subject_ref, correlation_id, attributes_json, payload_hash
                    ) VALUES (%s, %s, 'payment', %s, %s, 'migration-test', NULL, NULL, '{}', 'hash')
                    """,
                    (tenant_id, event_id, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:01+00:00"),
                )
                connection.execute(
                    """
                    INSERT INTO enterprise_network_outbox(
                        tenant_id, event_id, created_at, updated_at
                    ) VALUES (%s, %s, %s, %s)
                    """,
                    (tenant_id, event_id, "2026-01-01T00:00:01+00:00", "2026-01-01T00:00:01+00:00"),
                )
                raise RuntimeError("rollback test")

        assert connection.execute(
            "SELECT COUNT(*) FROM enterprise_events WHERE tenant_id=%s AND event_id=%s",
            (tenant_id, event_id),
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM enterprise_network_outbox WHERE tenant_id=%s AND event_id=%s",
            (tenant_id, event_id),
        ).fetchone()[0] == 0

        with connection.transaction():
            connection.execute(
                """
                INSERT INTO enterprise_events(
                    tenant_id, event_id, event_type, occurred_at, received_at,
                    source, subject_ref, correlation_id, attributes_json, payload_hash
                ) VALUES (%s, %s, 'payment', %s, %s, 'migration-test', NULL, NULL, '{}', 'hash')
                """,
                (tenant_id, event_id, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:01+00:00"),
            )
            connection.execute(
                """
                INSERT INTO enterprise_network_outbox(
                    tenant_id, event_id, created_at, updated_at
                ) VALUES (%s, %s, %s, %s)
                """,
                (tenant_id, event_id, "2026-01-01T00:00:01+00:00", "2026-01-01T00:00:01+00:00"),
            )

        assert connection.execute(
            "SELECT COUNT(*) FROM enterprise_events WHERE tenant_id=%s AND event_id=%s",
            (tenant_id, event_id),
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM enterprise_network_outbox WHERE tenant_id=%s AND event_id=%s",
            (tenant_id, event_id),
        ).fetchone()[0] == 1
    finally:
        connection.execute(
            "DELETE FROM enterprise_network_outbox WHERE tenant_id=%s", (tenant_id,)
        )
        connection.execute(
            "DELETE FROM enterprise_events WHERE tenant_id=%s", (tenant_id,)
        )
        connection.execute(
            "DELETE FROM enterprise_tenants WHERE tenant_id=%s", (tenant_id,)
        )
        connection.close()


def test_migration_runner_rejects_non_postgresql_urls():
    with pytest.raises(ValueError, match="PostgreSQL URLs only"):
        apply_migrations("sqlite:///tmp/fraudshield.db")
