# 01 — Product Architecture

## 1. Product statement

FraudShield AI Enterprise is a modular fraud-risk and digital-threat analysis platform. It ingests permitted events, evaluates them using explainable rules and (only when justified by data) machine-learning models, creates prioritised alerts, and supports human investigation.

It is not initially a payment switch, core banking system, telecom network control plane, endpoint detection suite or autonomous response agent.

## 2. Logical architecture

```text
Customer systems / approved connectors / demo data
                     |
              Ingestion gateway
                     |
        Validation + normalisation layer
                     |
          Tenant and policy boundary
                     |
       Shared detection orchestration
          /          |           \
   Rule engine   Model adapter   Threat intelligence
          \          |           /
             Risk explanation
                     |
          Alert + case management
                     |
 Dashboard / reports / API / audit trail
```

### Shared platform services

1. **Tenant service:** organisations, tenant settings, module entitlements and tenant status.
2. **Identity and access:** users, roles, sessions, MFA support and scoped permissions.
3. **Ingestion gateway:** validates schemas, authenticates connectors, rate-limits requests and assigns tenant context from trusted credentials—not from an untrusted body field.
4. **Normalisation:** converts approved source events into a canonical event shape while preserving source references.
5. **Detection orchestration:** calls only the enabled module's detectors and records their versions.
6. **Rules engine:** deterministic, versioned rules with explicit reasons and configurable thresholds.
7. **Model adapter:** optional interface for a trained model. It must be possible to run the product with the model disabled.
8. **Risk explanation:** score, reasons, evidence references, detector versions, limitations and recommended human review.
9. **Alert and case management:** assignment, triage status, notes, outcomes and closure reason.
10. **Audit service:** append-oriented record of security-sensitive actions and evaluation decisions.
11. **Reporting:** activity, alert volumes, model/rule performance and evaluation metrics.
12. **Integration adapters:** customer-approved APIs, webhooks, file imports and SIEM/ticketing integrations.

## 3. Module boundaries

Each module should expose the same internal contract:

- `supports(event_type)`
- `validate(event)`
- `analyse(event, tenant_policy)`
- return a structured result containing `findings`, `risk_score`, `severity`, `evidence`, `explanation`, `detector_version` and `needs_human_review`.

Modules must not query another tenant's records. Module code should not bypass the shared authorisation, audit, retention or policy services.

### Module registry

Use a registry/configuration mechanism such as:

```yaml
modules:
  banking:
    enabled: true
  telecom:
    enabled: true
  phishing:
    enabled: true
  enterprise:
    enabled: false
```

This is illustrative configuration only. Effective module availability must be checked server-side against tenant entitlements and permissions. A hidden UI menu is not an access-control mechanism.

## 4. Canonical event

All source-specific input should be mapped to a canonical event envelope. See `08_API_CONTRACT.md`.

Important rules:

- Use UTC timestamps internally and retain source timezone metadata when useful.
- Use opaque customer references rather than full account, phone, email or identity values wherever possible.
- Keep source payloads minimised; do not store raw payloads by default.
- Validate currency codes, amount ranges, event types and payload sizes.
- Treat all external text, URLs, email bodies and connector responses as untrusted input.
- Keep event time separate from ingestion time.

## 5. Multi-tenancy model

Every customer-owned record must carry a tenant identifier. The tenant ID must be derived from authenticated server-side context. Enforce tenant access in both application services and the database where supported.

Recommended controls:

- Database row-level security (RLS) or an equivalent database isolation strategy.
- Tenant-scoped repository/service methods; avoid unrestricted queries from route handlers.
- Tests proving Tenant A cannot read, update, delete or infer Tenant B data.
- Tenant-specific retention and export settings.
- Tenant-scoped API keys, revocation, rotation and rate limits.
- Per-tenant encryption-key separation where feasible for the selected hosting architecture.
- No shared demo credentials across prospective customers.

For a high-assurance bank deployment, evaluate a dedicated database, dedicated deployment or customer-controlled hosting option rather than promising that a shared deployment is suitable for every buyer.

## 6. Risk scoring

A 0–100 score can be used as an **operational priority score**, not as a probability of fraud unless formally calibrated and validated as such.

Illustrative initial bands, to be calibrated with test data and customer risk owners:

- 0–29: Low
- 30–59: Moderate
- 60–79: High
- 80–100: Critical

Do not set these bands as final universal truth. Each module and customer may need different thresholds. Every alert must explain which signals contributed and what information is missing.

A risk score must not be presented without:

- detector/model version;
- rule IDs and evidence references;
- evaluation time;
- known limitations;
- an option for analyst feedback or correction.

## 7. Recommended implementation approach

The actual repository stack takes precedence. If the repository is already Python-based, retain its framework and conventions. A reasonable Python-oriented target, only if a stack decision is still needed, is:

- API: FastAPI or the existing equivalent;
- validation: Pydantic or the existing schema system;
- database: PostgreSQL;
- migrations: Alembic or existing migration tooling;
- background work: a queue such as Celery/RQ only when asynchronous workload justifies it;
- UI: preserve the current frontend and component system;
- testing: pytest or the existing test runner;
- deployment: containerised, environment-driven configuration.

Do not introduce Redis, a message broker, Kubernetes, microservices or an ML platform just to look enterprise-ready. Start with a modular monolith unless measured scale or customer deployment requirements justify splitting services.

## 8. Core product entities

- Tenant
- User
- Role / Permission
- API Credential / Connector
- Event
- Detection Finding
- Alert
- Case
- Case Note
- Rule / Rule Version
- Model Version
- Evidence Reference
- Audit Entry
- Evaluation Session
- Module Entitlement
- Retention Policy

## 9. Design principles

- Explainability before opaque AI claims.
- Rules-first, models only when labelled data justifies them.
- Human-reviewed decisions for consequential outcomes.
- Synthetic data for public demonstrations.
- Tenant isolation by design.
- Least privilege and default-deny access.
- Versioned schemas and APIs.
- Every important action auditable.
- No destructive production action in the initial release.