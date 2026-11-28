# PostgreSQL schema migrations

## Scope of this first migration

The PostgreSQL baseline in `migrations/postgres/0001_tenant_platform.sql` creates the current tenant-platform schema:

- 22 tables covering bank tenants, credentials, events, graph data, assessments, alerts, case management, shared intelligence, gateway connectors/nonces/quotas, bank onboarding, and the network outbox.
- The operational indexes required for event lookup, tenant filtering, outbox due-job scans, and worker lease expiry.
- A PostgreSQL `BIGSERIAL` audit key in place of SQLite's `AUTOINCREMENT` syntax.

Event timestamps remain `TEXT` in this baseline to preserve the application's existing ISO-8601 storage contract. The event table and outbox table are provisioned in the same PostgreSQL database. This makes a future runtime transaction able to commit an accepted event and its deferred network-analysis job atomically.

## Apply migrations

Use a dedicated, empty or explicitly approved PostgreSQL database. Supply the DSN through an environment variable; never commit it or paste it into logs:

```bash
export FRAUDSHIELD_POSTGRES_MIGRATION_URL='postgresql://USER:PASSWORD@HOST:5432/DATABASE?sslmode=require'
python -m scripts.migrate_postgres
```

The runner:
- accepts PostgreSQL URLs only;
- records applied versions in `fraudshield_schema_migrations`;
- applies pending DDL and its version record in one transaction;
- takes a transaction-scoped advisory lock so concurrent release jobs cannot apply the same migration at the same time;
- does not print the DSN.

Do not point this migration runner at the existing SQLite file. Do not use a populated database without a verified backup and an approved migration plan. This baseline is additive and does not drop tables.

## Important current boundary

This is the PostgreSQL schema and migration foundation, **not the application cutover**. The running FraudShield tenant store and network worker still use SQLite. This migration does not copy historical SQLite records, does not change the application's connection settings, and does not make multiple application replicas safe.

The next runtime phase must introduce a PostgreSQL transaction adapter, replace SQLite write-lock assumptions with tenant/row-level locking, and claim outbox jobs with PostgreSQL row locks (for example, `FOR UPDATE SKIP LOCKED`). The accepted-event insert and outbox insert must remain in one transaction. Only after those paths pass PostgreSQL integration tests should an approved data copy and cutover be considered.

Before live bank data is accepted, the target must be an institution-approved managed PostgreSQL service with TLS/CA validation, restricted credentials, connection-pool limits, encryption and key-management controls, tested backups and point-in-time recovery, monitoring, retention controls, and an independent security review.
