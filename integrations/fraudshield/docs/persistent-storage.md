# Persistent database storage

## One database path for the current application

The current application, tenant event store, network-analysis outbox and World Bank cache use the same `FRAUDSTOP_DB` SQLite path. The container image and Docker Compose configuration use the existing database filename:

```text
/data/fraudstop.db
```

Keeping this filename preserves compatibility with existing Compose volumes; an upgrade must not silently create a new empty database under a different filename.

The image creates `/data`, grants the non-root application user (UID 10001) write access, and declares `/data` as a Docker volume. This avoids writing the application database into `/tmp` or the image's read-only application code directory.

## Docker Compose

The supplied Compose configuration mounts the database directory on the named `fraudstop-data` volume and publishes host port 8000 to the application's container port 3000:

```bash
docker compose up -d --build
docker compose ps
docker compose logs -f fraudstop
```

The named volume survives ordinary container replacement and `docker compose down`. **Do not run `docker compose down --volumes` (`-v`) unless you intend to delete the database volume.** Back up the database regularly and test restoration before relying on it.

## Other container platforms

A Docker volume declaration is not a substitute for configuring durable storage in every hosting platform. Attach a persistent writable volume to `/data`, or set `FRAUDSTOP_DB` to a file path inside the platform's mounted persistent volume. The application process runs as UID 10001; the mounted directory must be writable by that user (or by the platform's configured runtime identity).

For example, when a platform mounts durable storage at `/mnt/fraudshield-data`, configure:

```text
FRAUDSTOP_DB=/mnt/fraudshield-data/fraudstop.db
```

Do not point `FRAUDSTOP_DB` at `/tmp`, an image layer, or an unmounted container directory. A restart test should confirm that accepted records and pending network-analysis outbox jobs remain available after the container is replaced.

## Operational boundary

This improves single-container durability when the deployment attaches a persistent volume. It does **not** turn SQLite into a high-availability multi-replica database, provide point-in-time recovery, encrypt the database at rest, or replace a tested backup/restore process. Do not run multiple application replicas against the same SQLite file or an unverified network filesystem.

The PostgreSQL schema foundation is documented in [PostgreSQL schema migrations](postgresql-schema-migrations.md). That migration creates an empty PostgreSQL tenant-platform schema and is tested in CI, but the running application still uses SQLite. It does not copy records or perform runtime cutover. Keep the current SQLite configuration until a separate, fully tested PostgreSQL runtime migration and approved data-migration plan are complete.

Before live bank data is accepted, use an appropriately secured managed database, managed key storage, tested backups and recovery, retention controls, and independent operational/security review.

## Network outbox worker ownership

The deferred network-analysis worker stores a random lease token and a five-minute lease expiry when claiming a job. Every claim cycle can reclaim expired leases. Before persisting graph findings, the worker verifies the current token and uses a token-conditional completion update, so a worker whose job was reclaimed cannot overwrite the replacement worker's result. The bank operations view shows the lease expiry but not the token. Automatic retries remain capped and scheduled as described in the bank onboarding guide.

This is an evaluation-grade concurrency safeguard on the SQLite-backed queue. It is not a distributed lock service, does not prevent duplicate computation by an expired worker, and does not make a shared SQLite file suitable for multiple application replicas. Production multi-instance processing still requires an institution-approved managed database and queue with tested leasing/visibility-timeout semantics, monitoring, failover, and idempotent consumers.
