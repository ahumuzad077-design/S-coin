# 00 — Current Repository Context and Integration Notes

## Repository inspected

- Repository: `ahumuzad077-design/fraudshield-ai.`
- Default branch at inspection: `main`
- Base commit inspected: `bf79cfd79ed07597928616f6c433e19af170f3cb`
- Documentation is being staged on `docs/fraudshield-enterprise-roadmap`.
- Repository root contains `app/`, `tests/`, `web/`, Docker files, `requirements.txt`, `README.md`, `SECURITY.md` and research notes.

## What exists today

Based on the repository's current README and tracked files:

- **Backend:** Python with FastAPI and Pydantic.
- **Frontend:** a responsive HTML/CSS/JavaScript interface in `web/index.html`, served by the API.
- **Persistence:** SQLite demo store with fictional/synthetic seeded records.
- **Runtime:** Dockerfile and Docker Compose.
- **Tests:** pytest / FastAPI TestClient. The README reports API and regression coverage, including a 1,200-input deterministic scoring stress test.
- **Current detections:** illustrative transaction rules and explainable signals, including amount threshold, new beneficiary, transaction velocity, shared-device flag and location-context mismatch.
- **Current workflows:** transaction alert review, case decision capture, audit view, risk simulator and synthetic relationship/context analysis.

## Important gaps explicitly stated by the current project

The current README and SECURITY.md state that:

- the data is synthetic and the score is a deterministic rule-based triage score, not a calibrated fraud probability or trained model;
- no bank integration is present and no payment/transaction is automatically blocked;
- authentication and role-based authorisation are not implemented;
- the demo audit log is not tamper-proof;
- SQLite is for local demonstration only;
- tenant isolation, production identity/MFA, managed database, live connectors, monitoring and independent security/model validation remain future work.

These are material release constraints. The enterprise roadmap must not be represented as if those controls or integrations already exist.

## Product naming note

The current root README and interface identify the existing prototype as **FraudStop AI**. The roadmap in this folder describes the proposed wider product direction as **FraudShield AI Enterprise**. This documentation commit does not rename the existing UI, API, package metadata or public-facing product. Treat any branding consolidation as a separate deliberate change.

## Implementation rules for this repository

1. Preserve the current FastAPI/Pydantic/Python/pytest and browser-UI conventions unless a documented architecture decision justifies a change.
2. Begin implementation with a local baseline run of the existing test suite and a code/security inventory.
3. Prefer a modular monolith and incremental database migrations over premature microservices or broad rewrites.
4. Use synthetic fixtures and mock connectors until a customer-specific legal, privacy, security and integration review authorises another data source.
5. Do not expose the current demo publicly or use real customer information until authentication, authorisation, isolation and other release gates have been implemented and independently reviewed.
6. Keep each implementation stage in a separate code branch/PR with tests and release evidence.

## Scope of this documentation change

This change adds documentation only. It does not modify runtime code, scoring logic, database schema, API routes, frontend behaviour, Docker configuration or dependencies. No production feature is claimed as implemented.
