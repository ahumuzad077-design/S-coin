# 09 — Test Plan and Release Gates

## 1. Test layers

### Unit tests

- event schema validation;
- normalisation and timestamp handling;
- each rule's positive and negative cases;
- risk aggregation and score bounds;
- module entitlement checks;
- URL parser edge cases;
- email header parsing;
- safe output rendering.

### Integration tests

- authenticated event ingestion;
- alert generation;
- case workflow;
- audit trail creation;
- API key expiry and revocation;
- migrations and rollback;
- demo reset flow.

### Security tests

- cross-tenant read/write denial;
- broken object-level authorisation;
- privilege escalation attempts;
- expired/revoked token rejection;
- rate-limit enforcement;
- injection and malformed payloads;
- oversized file and request handling;
- secret leakage in logs/errors;
- unsafe HTML/script handling;
- SSRF safety tests before any URL-fetch capability is enabled.

### Detection evaluation

For every scenario, include:

- a positive fixture expected to alert;
- a benign near-neighbour expected not to alert;
- boundary fixtures around thresholds;
- missing-field and low-quality-data fixtures;
- labelled expected result and rationale.

## 2. Metrics definitions

- Precision = TP / (TP + FP)
- Recall = TP / (TP + FN)
- False-positive rate = FP / (FP + TN)
- False-negative rate = FN / (FN + TP)
- F1 = 2 × (precision × recall) / (precision + recall)
- Detection latency = detection timestamp − event occurrence timestamp, with clock and queue assumptions documented.

If a denominator is zero, report the metric as unavailable rather than forcing it to zero. Always show sample size and class balance.

## 3. Stage release gates

| Stage | Must pass before moving on |
|---|---|
| 1 Core | Tenant isolation, RBAC, audit, schema validation, secret scan, baseline CI and repeatable deployment setup |
| 2 Banking/Telecom | Explainable module alerts, positive and benign fixtures, analyst feedback, no autonomous action |
| 3 Phishing/Enterprise | Safe parsing, no unsafe URL fetch, tenant-protected brand lists, no active HTML/attachment execution |
| 4 Demo | Isolated synthetic data, reset process, repeatable scenarios, truthful metrics and short-lived accounts |
| 5 Evaluation | Technical pack, privacy/security review, controlled evaluator access, agreed pilot metrics and written authorisation |

## 4. Minimum CI checks

Use equivalents compatible with the existing stack:

- formatting and lint;
- unit and integration tests;
- type checking where supported;
- dependency vulnerability scan;
- secret scanning;
- static application security analysis;
- migration validation;
- build verification.

Do not make a scanner's green status equivalent to a full security review. Triage findings and document accepted risks.

## 5. Release checklist

- [ ] Build from a clean checkout.
- [ ] Apply migrations to a clean database.
- [ ] Run all tests.
- [ ] Run security and dependency scans.
- [ ] Verify no secrets or real personal data in fixtures.
- [ ] Verify tenant-isolation tests.
- [ ] Verify audit records for privileged actions.
- [ ] Verify monitoring and error handling.
- [ ] Verify backup and restore where relevant.
- [ ] Verify demo account expiry and reset.
- [ ] Review release notes and known limitations.