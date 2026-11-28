# Bank onboarding, tenant isolation and transaction latency

## Current status

This milestone adds a controlled bank onboarding workflow and an authenticated Bank Developer Portal. It extends the existing tenant event API; it does not create a live connection to a core banking platform and does not represent regulatory approval or production readiness.

## Bank onboarding lifecycle

A Fraud Shield platform administrator creates a bank application through `POST /api/v1/platform/banks`. Each application receives a new tenant ID and a profile containing the institution's legal name, country, licence reference and core banking platform.

The status workflow is:

1. `submitted` — application recorded.
2. `in_review` — institutional, legal, security and operational checks are underway.
3. `sandbox` — evaluation access may be issued.
4. `approved` — the institution has passed the internal onboarding gate. This status alone does not enable production credentials or a production connector.
5. `rejected` — application declined.

Only a platform administrator can create applications, move their status or issue the initial tenant administrator credential. A bank tenant administrator can manage its own integration metadata, issue restricted developer credentials and revoke its own tenant credentials. Every bank-facing read and write is scoped to the tenant resolved from the bearer credential; clients cannot choose a tenant ID in request bodies.

## Credential lifecycle

The current build issues `fs_eval_` keys only. They are one-time displayed, stored server-side as SHA-256 hashes, expiry-checked, revocable and tied to a tenant, actor and role. They are for sandbox evaluation, not production banking. Production `fs_live_` keys must not be issued until enterprise key management, mTLS, credential rotation, secret-manager integration, access review and independent security testing are implemented.

The first platform administrator is bootstrapped offline:

```bash
python scripts/provision_platform_admin.py \
  --actor-id fraudshield-operations-admin \
  --label initial-platform-admin
```

The script prints one key once. Place it in an approved secret manager. Do not put it in Git, email, browser local storage or a shared document.

## Bank Developer Portal

Open `/bank-portal` and enter the tenant administrator's sandbox key. The portal supports:

- Reading the authenticated bank profile and onboarding stage.
- Selecting a core banking platform and integration pattern.
- Viewing the shared event ingestion endpoint.
- Issuing restricted analyst, auditor or evaluator credentials.
- Listing and revoking active tenant credentials.

The portal holds the entered key in JavaScript memory only. It does not store it in local or session storage. The integration form stores only non-secret connection metadata. Do not submit passwords, private keys, client secrets, account data or customer records through the portal.

## Transaction flow and 200 ms objective

The bank transaction endpoint remains `POST /api/v1/events`. The synchronous path validates the minimised event, authenticates the tenant, runs the deterministic Banking Shield assessment, persists the event and assessment in the configured file-backed event database, and returns a small response.

For onboarded bank tenants, synchronous network-graph analysis is disabled on the critical path for both the original tenant event endpoint and the signed Bank Integration Gateway. Each accepted banking event is instead written to a durable analysis outbox in the same configured database file. The background network worker reads the persisted event history, calculates relationship patterns and stores tenant-scoped graph findings. The signed gateway applies the registered connector's server-side tenant binding first, then uses the same onboarding check and outbox behavior. This avoids scanning a large transaction history while the bank is waiting for the initial response; non-onboarded evaluation tenants retain synchronous network analysis.

For bank-to-core-banking traffic, use the signed endpoint `POST /api/v1/gateway/{connector_id}/events`. The gateway applies a **186 ms application-side deadline**, leaving headroom inside the 200 ms service-processing objective. Connector lookup, request-body receipt, rate/nonce reservation, deterministic Banking Shield assessment, event persistence, audit recording and assessment retrieval all count toward this deadline. Database and assessment work runs in a bounded worker pool so a slow backend cannot hold the HTTP request open indefinitely. The signed gateway reports `X-FraudShield-Processing-Ms`, `Server-Timing` and `X-FraudShield-Latency-Budget` headers.

If the deadline expires, worker capacity is exhausted, or the database cannot commit, Fraud Shield returns a generic HTTP 503 with `Retry-After: 1`, `risk_assessment: null` and `transaction_action: REVIEW_OR_RETRY_PER_BANK_POLICY`. It does **not** return a partial score, transaction attributes, tenant metadata, SQL errors, internal paths or submitted secrets, and it never converts a timeout into an approval. The bank must apply its own fail-closed/manual-review policy; Fraud Shield does not itself pause, approve, reject, reverse or execute a payment.

A worker already writing when its HTTP deadline expires is not forcibly interrupted mid-transaction. It may finish committing the event after the bank has received the generic timeout response. A retry must preserve the same `event_id` and payload while using a fresh timestamp and nonce; tenant-scoped event-ID idempotency prevents a second ledger event if the first write committed. The bank should reconcile the event ID before retrying the payment decision.

The 186 ms limit is an application-response deadline, **not** an end-to-end guarantee across the bank's adapter, TLS/network transit, hosting region or core-banking system. The separate authenticated `POST /api/v1/events` evaluation endpoint still reports observed processing time and uses the same short SQLite lock timeout, but the strict gateway deadline applies to the signed bank integration path. Do not describe Fraud Shield as meeting a production 200 ms SLA until representative peak-load p50/p95/p99 and bank-side round-trip tests prove it.

## Transaction retention and pattern analysis

Every accepted minimised event is written to `enterprise_events` in the `FRAUDSTOP_DB` database file. The same database stores the durable network-analysis outbox, pseudonymised graph nodes and edges, assessments and alerts. It is a file-backed transaction ledger for the current development build, not a per-transaction loose JSON file store or high-availability production archive.

Do not store direct identifiers such as account numbers, card numbers, phone numbers, national IDs, names, PINs, OTPs or passwords in the event payload. Use tenant-scoped opaque references. Request-validation responses omit submitted input values, so an accidentally supplied secret is not echoed back in a validation error. The SQLite file must live on a persistent, backed-up volume to survive container replacement; a local or ephemeral container file is not a production durability guarantee. Before real bank data is used, migrate to managed encrypted PostgreSQL and encrypted object/archive storage with external KMS/HSM-backed key management, strict retention and deletion controls, backups, recovery testing and tamper-evident audit logs.

## Integration patterns

Supported metadata options are REST API, SOAP, enterprise message queue, secure file exchange and private network link. The bank's connector must map its core banking events to the approved Fraud Shield event schema and post them to `/api/v1/events`. A bank-specific adapter and connectivity test are still required for each core banking platform. No passwords or connection secrets are stored by the onboarding endpoints.

## API endpoints

### Platform administration

- `POST /api/v1/platform/banks`
- `GET /api/v1/platform/banks`
- `GET /api/v1/platform/banks/{tenant_id}`
- `PATCH /api/v1/platform/banks/{tenant_id}/status`
- `POST /api/v1/platform/banks/{tenant_id}/credentials`

These routes require a `platform_admin` role.

### Bank administration

- `GET /api/v1/bank/me`
- `GET /api/v1/bank/integration`
- `PUT /api/v1/bank/integration`
- `GET /api/v1/bank/credentials`
- `POST /api/v1/bank/credentials`
- `POST /api/v1/bank/credentials/{credential_id}/revoke`

Tenant administration routes require the appropriate tenant-scoped `tenant_admin` role.

## Release gates

Before a live bank pilot: managed database and durable queue, bank-specific adapters, mTLS, OAuth/client authentication, rate limiting and quotas, external secret management, encryption at rest, data residency and retention sign-off, operational monitoring, incident response, load tests, p95/p99 latency results, independent penetration testing, model/rule validation, and the bank's legal and regulatory approvals.


## Network-analysis outbox operations

The outbox stores a durable work item for each accepted bank event that requires deferred graph analysis. Bank administrators can inspect only their own tenant's queue:

- `GET /api/v1/bank/network/outbox?limit=50`
- `POST /api/v1/bank/network/outbox/{event_id}/retry`

These endpoints require the bank's `tenant_admin` credential. The response contains queue status counts, oldest pending age, event IDs, attempt counts and sanitised exception class names. It does not return the original event body, attributes or customer references.

Fraud Shield platform administrators have a cross-tenant operations view:

- `GET /api/v1/platform/network/outbox` — aggregate counts grouped by tenant.
- `GET /api/v1/platform/network/outbox?tenant_id={tenant_id}` — inspect one tenant's queue.
- `POST /api/v1/platform/network/outbox/{tenant_id}/{event_id}/retry` — manually requeue one failed job.

Manual retry is allowed only for jobs in `failed` status. It resets the current worker attempt counter, preserves a separate manual retry count, and records the named operator in the tenant audit log. Each job is capped at three manual requeues; exhausted jobs require operator investigation rather than unlimited replay. The worker still performs the actual graph analysis asynchronously.

Automatic worker retries are limited to three attempts. After a failed attempt, the job returns to `pending` with a scheduled `next_attempt_at` (one-second delay after the first failure and five seconds after the second); the worker does not claim it before that UTC timestamp. On the third failed attempt the job is moved to `failed`, where an authorised bank or platform administrator can inspect and manually requeue it within the existing three-requeue limit. The queue view exposes `next_attempt_at` and only the sanitised exception class. If the application restarts with a job still marked `processing` for more than two minutes, startup recovery requeues it when automatic attempts remain, or marks it `failed` when the attempt budget is exhausted. A recovered job is tagged with the generic `WorkerInterrupted` error class when no earlier error exists.

Each claimed job also receives a random ownership token and a five-minute lease expiry. Worker claim cycles reclaim expired leases, including when another worker process is already running. Before writing graph results, the worker checks that it still owns the current lease; its completion and failure updates are conditional on the same token. If another worker has reclaimed the job, the older worker discards its result instead of overwriting the newer owner's state. Queue monitoring exposes the lease expiry but never the token. This fencing limits stale-worker writes; it does not prevent duplicate computation while an expired worker is still running, and it does not make the SQLite queue safe for multiple application replicas or replace a managed queue/database.

The monitoring routes are operational controls for the current SQLite-backed evaluation queue. They are not a substitute for externally monitored queue infrastructure, alerting, durable multi-instance workers, or a managed production message broker.


### SQLite evaluation write-path tuning

The persistent local evaluation database is initialised in SQLite WAL mode and uses a bounded 150 ms busy timeout by default. This improves reader/writer coexistence and gives short concurrent write bursts a bounded opportunity to serialize. SQLite still permits only one active writer at a time; WAL is not a substitute for the managed PostgreSQL runtime cutover described in the PostgreSQL migration guide. The timeout remains bounded by the gateway's 186 ms application processing deadline, and any request that cannot complete a trustworthy commit returns an unavailable/review result rather than an approval.
