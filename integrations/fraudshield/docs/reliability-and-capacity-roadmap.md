# FraudShield reliability, overload protection and scale-readiness plan

**Prepared:** 16 November 2026  
**Purpose:** Engineering response to enterprise questions about availability, overload and sustained transaction throughput.

## 1. Executive position

No software provider can honestly guarantee that a service will never experience downtime. FraudShield should make a more defensible commitment: design for fault tolerance, detect failures quickly, shed excess load safely, recover predictably, and publish measured service levels supported by operational evidence.

The long-term scale objective discussed for planning is **10 billion transactions per hour**, equal to approximately **2,777,778 transactions per second** and **240 billion transactions per day**. This is an aspirational engineering target. It is not the measured capacity of the current prototype, and it must not be represented to a customer as a tested capability.

At an illustrative 1 KiB per transaction, the target would imply about 2.8 GB/s of raw event payload before protocol overhead, replication, indexes, logs and derived data. It therefore requires a distributed architecture and substantial infrastructure, not simply a larger application server.

## 2. What the current code already does

The repository snapshot reviewed for this plan includes several useful controls:

- The signed gateway has a bounded application-side worker pool (16 executor threads) and a bounded in-flight semaphore (32 slots). This limits queued work inside one application process rather than allowing an unbounded in-memory backlog.
- The gateway uses an application-side screening budget of 186 ms. The code explicitly states that this is not an end-to-end network SLA.
- When the gateway reaches capacity, its screening deadline, or a storage failure, it returns an unavailable response and explicitly says that no approval was issued. This is safer than silently approving a transaction because the fraud check could not run.
- Signed events include timestamp/nonce checks and an idempotency-aware persistence path. Retries with the same event identifier are designed to avoid duplicate side effects.
- The gateway bounds request bodies. The API documentation describes a separate batch endpoint with a maximum of 25 events per request.
- Gateway quota defaults are 600 requests per minute and 100,000 per day. Deployment-wide configuration ceilings in the current code are 1,000,000 requests per minute and 1,000,000,000 per day. These are API-request limits, not a measured event-throughput benchmark; batch and quota accounting must be validated together before deriving a transaction rate.
- Onboarded-bank network analysis is deferred through a persistent outbox instead of being performed in the synchronous transaction-screening path. The worker includes lease recovery and retry handling for transient errors.
- The tenant store selects PostgreSQL when the production environment flag and a protected DATABASE_URL are supplied. SQLite remains available for isolated tests and development.
- The container has a restart policy and health check in the repository's Docker Compose example. The release workflow includes a host-side blue/green deployment step and checks the live release SHA when that deployment is enabled and its required host configuration is present.

These are meaningful foundations. They are not proof of horizontal scale, high availability, multi-region recovery, or a production SLA.

## 3. Current gaps and facts to verify

The following limitations must be addressed or verified before any institution relies on FraudShield for live decisions:

1. **Process-local capacity:** the 16-thread executor and 32 in-flight semaphore are local to one application process. They are not a distributed queue and do not prove what multiple instances can sustain.
2. **Application topology:** the repository Dockerfile starts Uvicorn without an explicit multi-worker configuration. The Docker Compose example describes one application service. The host-side deployment script is external to this repository, so its replica count, host redundancy and failover behavior have not been independently verified here.
3. **Health checks:** the health endpoint currently returns a basic application status and release identifier. It does not establish that PostgreSQL, the event-ingestion path, the outbox worker or other required dependencies are healthy. A shallow health response must not be treated as proof of readiness.
4. **Persistence and state:** production tenant events are intended to use PostgreSQL. Confirm that the live host actually supplies the production environment flag, managed PostgreSQL URL, connection-pool settings, backup policy, replica/failover configuration and restore procedures. The public-data service still has its own SQLite connection path.
5. **Gateway policy:** the default quota is deliberately conservative for evaluation. Do not increase production limits until the capacity model, database behavior, load tests and customer-specific operating policy justify the change.
6. **Synchronous scoring:** the primary gateway screening path performs authentication, event validation, rule analysis and persistence inside the bounded request path. The current design does not demonstrate the target's multi-million-event-per-second throughput.
7. **Release evidence:** the latest main-branch CI run visible during this review (14 November 2026) failed, and the dependent release-artifact workflow was skipped. The repository's deployment job only runs when the deployment-enabled variable is true and the host secrets are configured. A merge therefore cannot be assumed to mean the application has deployed successfully.
8. **Operational evidence:** no verified uptime history, production incident record, sustained high-volume benchmark, database failover result, or recovery-time result is included in this repository snapshot.

Do not remove these controls or loosen limits just to make a synthetic load test report a larger number.

## 4. Target architecture for reliable enterprise operation

### A. Stateless, horizontally scaled API tier

- Run multiple application replicas behind a managed load balancer.
- Place replicas across separate availability zones or equivalent independent failure domains.
- Keep local application memory disposable: no critical session, queue or transaction state should exist only inside one process.
- Use readiness checks to remove an instance from traffic before shutdown or during dependency failure, and liveness checks to restart a wedged process.
- Roll out releases gradually (blue/green or canary), verify the new release against health and synthetic transactions, and roll back automatically if acceptance gates fail.

### B. Durable event-ingestion layer

- Introduce a replicated streaming broker or equivalent managed durable queue for sustained asynchronous ingestion.
- Partition events using a documented partition key, with tenant isolation and ordering requirements explicitly defined.
- Acknowledge ingestion only after the agreed durable-acceptance point. Make consumers idempotent because retries and redelivery are expected.
- Use bounded consumer concurrency, backpressure, retry with jitter, and a dead-letter path with replay controls.
- Retain the current bounded synchronous risk-decision path where the business requires an immediate response; do not replace a required fraud decision with an unconditional asynchronous accepted response.

### C. Separated processing pools

- Keep the latency-sensitive identity, validation and primary screening path isolated from graph enrichment, reporting, export, analytics and model-training work.
- Scale scoring workers and network-analysis workers independently.
- Apply per-tenant fair-use controls and global protection limits so one client cannot exhaust the whole service.
- Use circuit breakers and bounded timeouts around databases, broker operations and external dependencies.
- Shed or defer low-priority enrichment before compromising the primary screening path.

### D. Highly available data tier

- Use managed, highly available PostgreSQL for production tenant data, with automated failover and tested backups.
- Configure connection pooling and explicit pool limits per service replica so scaling app instances does not exhaust the database.
- Use appropriate indexes, partitioning/retention policies and archival for high-volume event history.
- Define point-in-time recovery, backup encryption, restore testing, replication lag alerts and a documented recovery point objective (RPO) and recovery time objective (RTO).
- Do not use a single local SQLite file as the production transaction store for a horizontally scaled deployment.

### E. Safe overload and failure behavior

- Bound every queue, thread pool, connection pool, request body and retry loop.
- Return explicit overload/unavailable responses such as 429 or 503 with a retry hint where appropriate.
- Preserve idempotency across client retries and worker replays.
- Never turn a timeout, database failure, full queue or lost dependency into a fraud-clear/approval result.
- Agree the business fallback with the institution: hold for review, route to an existing institution-controlled fallback, or apply another documented policy. FraudShield must not invent the bank's payment authorization policy.

### F. Monitoring and response

Collect and alert on:
- accepted, rejected, delayed and dropped events;
- offered versus completed transactions per second;
- p50, p95 and p99 end-to-end and internal processing latency;
- queue depth, oldest-message age, consumer lag and dead-letter counts;
- timeout, retry, duplicate and error rates;
- CPU, memory, network, disk I/O, database connections, lock waits, replication lag and storage growth;
- screening outcomes, unresolved/unknown decisions and investigation queue age;
- uptime, health-check failures, failover events and time to recover.

Use centralized logs, metrics and traces with correlation IDs. Do not log raw payment credentials, customer identifiers or full sensitive transaction payloads.

## 5. Availability and capacity validation plan

No production capacity claim should be made until the test environment resembles the intended deployment and results are repeatable.

### Stage 1 — Functional correctness

- Generate fictional records only.
- Confirm the application accepts the documented event contract.
- Keep ground-truth labels separate from the scoring input.
- Verify authentication, tenant isolation, idempotency, event ordering expectations and error handling.
- Check that an overload response never becomes an approval.

### Stage 2 — Controlled throughput ramp

Increase offered load gradually (for example 10, 100, 1,000, 10,000, 100,000 transactions/second and higher only when infrastructure is ready). Record the sustainable accepted rate, not just the offered generator rate.

At every step, record p50/p95/p99 latency, success and rejection rates, queue growth, database saturation, CPU, memory and network use. Stop automatically at agreed safety thresholds.

### Stage 3 — Soak and burst

- Sustain each accepted test tier long enough to expose connection leaks, queue growth, memory pressure and database contention.
- Test short bursts above the expected peak, then verify controlled shedding and recovery.
- Verify that backlog drains after the burst without duplicate downstream effects or missing accepted events.

### Stage 4 — Failure-injection exercises

Under controlled synthetic load, test:
- kill one API replica;
- restart a scoring worker;
- make the broker temporarily unavailable;
- trigger PostgreSQL failover or a controlled connection interruption;
- introduce network latency and transient errors;
- fill a bounded queue and verify backpressure;
- deploy a new release and roll it back.

Measure service impact, lost or duplicate accepted events, recovery time, queue drain time and whether the decision path stayed safe. Do not conduct destructive tests against Airtel or any live production environment without written authorisation and a jointly approved test window.

### Stage 5 — Institution-supervised pilot

Agree a single use case, load envelope, data contract, security model, fallback policy, support contacts, incident escalation, maintenance window, measurement plan and acceptance criteria with the institution. Start with synthetic data, then only move to authorised data after written security, privacy, legal, procurement and technical approval.

## 6. Candidate service objectives to negotiate

These are proposed discussion points, not current measured service levels or a contractual commitment:

- Availability objective for a supervised pilot, measured at the agreed service boundary.
- p95 and p99 decision latency targets under a named transaction mix and load.
- Maximum permitted rejected/unknown decision rate during normal operations.
- Maximum event-loss rate (accepted events should be durably accounted for).
- RPO/RTO targets for database or region failure.
- Support response and escalation times.

A service-level agreement must define measurement windows, exclusions, dependencies, maintenance, reporting and remedies. Publish actual observed test results alongside any objective.

## 7. What to tell the Airtel advisor

> "Your question about availability is exactly the right one. We would not ask Airtel to trust a fraud system simply because it works in a demonstration. No responsible provider can promise that software will never go down. Our approach is to engineer for resilience: multiple service instances, durable event handling, bounded queues and backpressure, database failover, continuous health monitoring, safe overload responses and tested recovery procedures.
>
> "FraudShield already has some foundations, including bounded screening capacity, idempotent signed-event handling and a deferred analysis outbox. We also recognise that the current prototype has not yet been validated at Airtel-scale throughput. We want to work with Airtel's architecture and operations teams to define the required load, availability and latency targets, then prove them through a controlled synthetic-data evaluation and failure-injection tests before proposing any live integration."

## 8. Release and production gate

The scale-test tools are safe to keep in the repository and run locally/CI at small volumes. They do not run a high-rate load test against the live service.

Before a production-scale trial:
- confirm the deployed branch, host topology and release SHA;
- confirm production PostgreSQL and its HA/backup/failover settings;
- add readiness/liveness checks that distinguish process health from dependency readiness;
- deploy multiple independent API replicas and independently scaled workers;
- add a replicated broker and agreed event-delivery guarantees;
- implement and verify connection-pool, rate-limit and global capacity policies;
- instrument dashboards and alerting;
- pass staged throughput, soak, failover and recovery tests;
- get written approval for the institution's test window and data boundary.

**Go/no-go rule:** no claim of 10 billion transactions per hour, production availability percentage or production-grade resilience until the corresponding architecture is deployed and the evidence has been independently reviewed.
