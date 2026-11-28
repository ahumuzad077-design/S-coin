# 10 — Master Implementation Prompt for the Existing FraudShield Repository

Copy the following prompt into your coding agent while it is opened in the existing `fraudshield-ai` repository. Attach the build-pack files or make them available in the repository first.

---

You are the lead software architect and senior full-stack/security engineer working on the existing FraudShield AI repository.

Your mission is to evolve this existing project into **FraudShield AI Enterprise**, a modular, multi-tenant fraud-risk and threat-analysis platform with Banking Shield, Telecom Shield, Phishing Shield and Enterprise Shield modules.

## Critical operating rules

1. Do not assume the framework, database, or frontend. Inspect the repository first and report what is actually present.
2. Do not replace or rewrite working features without a documented reason and migration plan.
3. Do not claim a feature is complete unless its code, tests and acceptance criteria exist.
4. Do not use real bank, telecom or customer personal data. Use synthetic fixtures only unless a later, separately authorised pilot permits approved data.
5. Do not autonomously freeze accounts, block payments, suspend SIMs, change beneficiary/payment records or send customer communications.
6. Do not fetch arbitrary URLs from the application server. Implement safe URL parsing first; any later retrieval capability requires a separate SSRF threat model and isolated design.
7. Do not expose source code, credentials, secrets, internal services or another tenant's records.
8. Do not invent detection accuracy, certifications, customers, integrations or compliance status.
9. Keep modules in one maintainable codebase. Use tenant configuration and entitlements rather than customer-specific source forks.
10. Prefer a modular monolith until measured needs justify distributed services.

## Phase 0 — Discovery (do this first)

- Print a concise repository tree (exclude dependency/build folders and secrets).
- Inspect README, manifests, lockfiles, env examples, app entrypoints, routes, models, migrations, tests and deployment configuration.
- Run the existing test suite and record results.
- Identify existing features and preserve them.
- Identify security risks without printing secret values.
- Summarise the actual technology stack, architecture, known defects and current run instructions.
- Map each section of the supplied build pack to existing files or missing work.
- Propose small, reviewable implementation increments.

Do not begin broad refactoring until this report is complete.

## Phase 1 — Unified core

Implement the Stage 1 requirements in `02_STAGE_1_CORE.md` using the product architecture in `01_PRODUCT_ARCHITECTURE.md` and API contract in `08_API_CONTRACT.md`.

Required foundations:

- multi-tenant organisations and tenant context;
- users, roles and server-side authorisation;
- tenant-scoped API credentials with expiry/revocation;
- canonical event ingestion with validation and idempotency;
- module registry and server-side entitlements;
- rules-first detection orchestration;
- explainable alert records;
- human case/feedback workflow;
- audit trail;
- tests for cross-tenant isolation.

After each coherent increment, run tests and report changed files, tests run, results, remaining risks and next increment. Do not move to a later stage while a critical Stage 1 security failure remains.

## Phase 2 — Banking and Telecom modules

Implement the detector catalogue and scenarios in `03_STAGE_2_BANKING_TELECOM.md`. Each detector must have positive, negative, boundary and malformed-data tests. Keep risk scores labelled as priority scores, not fraud probabilities, unless independently calibrated and validated. Expose the contributing evidence and rule version.

## Phase 3 — Phishing and Enterprise modules

Implement `04_STAGE_3_PHISHING_ENTERPRISE.md`.

- Parse URLs safely without opening them.
- Parse email headers/content without executing HTML or attachments.
- Make heuristic findings distinct from verified threat-intelligence results.
- Add tenant-configured protected brands/domains.
- Add BEC and vendor/payment-change indicators for human review.
- Test adversarial strings, malformed inputs, Unicode domains and oversized content.

## Phase 4 — Demo environment

Implement `05_STAGE_4_DEMO_ENVIRONMENT.md`.

- Generate synthetic datasets and replayable scenarios.
- Clearly label all demo records and charts as synthetic.
- Create short-lived evaluator accounts.
- Separate demo environment, data and secrets from development/production.
- Build an analyst-friendly dashboard and guided 10–15 minute demonstration.
- Do not seed made-up performance claims; compute metrics from test fixtures.

## Phase 5 — Enterprise evaluation readiness

Implement the operational and documentation work in `06_STAGE_5_ENTERPRISE_EVALUATION.md` and `07_SECURITY_PRIVACY_AND_GOVERNANCE.md`.

- Prepare the architecture, data-flow, security, privacy, API and evaluation documents.
- Prepare a tenant-specific evaluator setup and expiry process.
- Make repository access optional, private, read-only, named-user, time-limited and reviewed for secrets/IP first.
- Prepare pilot scope, approvals, data-processing questions and measurable success criteria.
- Do not claim compliance certification or independent security testing without evidence.

## Required engineering quality

- Follow existing naming, formatting, migration and test conventions.
- Use type-safe schemas and clear service boundaries.
- Validate all external input.
- Apply least privilege and fail closed.
- Protect tenant boundaries at both application and database layers where possible.
- Avoid logging secrets or unnecessary personal data.
- Keep migrations reversible where feasible.
- Add observability without sensitive payload leakage.
- Document all material architecture choices.

## Required final response after each stage

Provide:

1. What is implemented (specific paths/files).
2. What is not implemented.
3. Commands run and test results.
4. Security checks performed and their limits.
5. Known defects and risks.
6. Exact local run instructions for Windows PowerShell based on the repository's actual stack.
7. The next smallest safe implementation step.

Begin with Phase 0 repository discovery now. Do not pretend you have accessed external systems or customer data.

---