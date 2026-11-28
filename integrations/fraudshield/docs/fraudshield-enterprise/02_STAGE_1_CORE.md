# 02 — Stage 1: Unified Intelligence Core

## Objective

Create the reusable, secure foundation that all FraudShield modules depend on. Complete this before connecting any live customer system.

## Workstream A — Repository and architecture discovery

1. Inspect the repository tree, README, manifests, lockfiles, environment configuration, migrations, routes, models, tests and deployment files.
2. Record the actual frontend, backend, database, authentication, storage and hosting stack.
3. Run the existing test suite and record baseline failures before changing code.
4. Identify secrets, test credentials, hard-coded tenant assumptions and unsafe debug settings. Do not print secret values in reports.
5. Create a short architecture decision record (ADR) for every material change.
6. Do not rewrite the application merely to match this pack.

**Deliverable:** current-state architecture report, risks list, test baseline and a staged implementation plan mapped to the real repository.

## Workstream B — Multi-tenant foundation

Implement:

- tenant creation, activation/suspension and module entitlements;
- server-side tenant resolution from authenticated identity/API credential;
- tenant-scoped database access;
- roles: platform administrator, tenant administrator, analyst, auditor and read-only evaluator;
- server-side permission checks on every endpoint;
- tenant-scoped API credentials with expiry, revocation and rotation;
- tenant-aware audit records.

A platform administrator must not become an unrestricted silent backdoor. Privileged access should be restricted, justified and audited.

## Workstream C — Canonical ingestion

Implement a versioned canonical event schema and ingestion endpoint. Validate payload size, type, timestamp, source, required references and allowed attributes. Reject unknown or malformed events safely. Apply per-tenant limits and idempotency keys to prevent duplicate event submission.

Support the first connectors only as:

1. synthetic event generator;
2. controlled CSV import with schema validation;
3. authenticated REST endpoint / webhook simulator.

Do not connect to a live bank switch, mobile money platform, telco signalling network or customer production database at this stage.

## Workstream D — Detection and alert foundation

Implement a rules-first orchestration engine. Rules must be:

- versioned;
- enabled/disabled by authorised tenant policy;
- testable with fixtures;
- explainable, with stable rule IDs;
- logged with the rule version used;
- protected against unbounded execution or pathological inputs.

Create alert statuses such as `new`, `triaged`, `investigating`, `escalated`, `resolved` and `false_positive`. Keep alert status separate from risk severity.

## Workstream E — Case management and audit

Implement alert detail, assignment, analyst notes, status history, feedback labels, case closure reason and an audit trail. Audit who did what, when, on which tenant-scoped record, with request/correlation ID. Do not place unnecessary personal data or secrets in audit messages.

## Workstream F — Identity and hardening

At minimum:

- secure password hashing using a modern password-hashing library;
- session/token expiry and revocation;
- MFA support for administrators and evaluators;
- CSRF protection where cookie sessions are used;
- secure cookie settings;
- login and API rate limits;
- brute-force protections;
- input validation and output encoding;
- security headers and restrictive CORS;
- secrets in environment/secret manager, never committed;
- production mode must fail closed when essential secrets are missing.

## Minimum screens / endpoints

- sign-in and sign-out;
- tenant-scoped dashboard summary;
- event explorer (sanitised fields only);
- alert list and alert detail;
- case investigation panel;
- tenant/user/module administration;
- audit log viewer for authorised roles;
- health/readiness endpoint that exposes no secrets or internal topology.

## Stage 1 exit criteria

- Existing tests still pass or regressions are documented and resolved.
- Automated tests prove cross-tenant read/write isolation.
- API credentials are tenant-scoped, revocable and not stored in plaintext.
- Every alert has an explanation and detector version.
- Audit records exist for authentication, permission changes, API key lifecycle and case actions.
- No live production integration is required to demonstrate Stage 1.
- Secrets scan, dependency scan and baseline static checks run in CI.
- There is a repeatable local setup and migration process.

**Do not declare Stage 1 complete solely because the dashboard renders.**