# 08 — Initial API Contract

This is a starting contract. Adapt naming, authentication and response format to the existing repository conventions. All endpoints must enforce tenant scope and permissions server-side.

## 1. Event envelope

```json
{
  "schema_version": "1.0",
  "event_id": "evt_demo_000001",
  "event_type": "banking.transfer.initiated",
  "occurred_at": "2026-10-30T08:30:00Z",
  "source": {
    "system": "synthetic-demo",
    "connector_id": "demo-connector-01"
  },
  "subject_ref": "subj_demo_0051",
  "entity_ref": "acct_demo_0081",
  "attributes": {
    "amount": 250000,
    "currency": "UGX",
    "channel": "mobile_app",
    "beneficiary_ref": "bene_demo_003"
  },
  "labels": {
    "dataset": "synthetic",
    "scenario": "new_beneficiary_unusual_transfer"
  }
}
```

The caller must not be allowed to choose or override the authenticated tenant ID using this body. The server derives tenant context from the credential/session.

## 2. Suggested endpoints

| Method | Path | Purpose |
|---|---|---|
| POST | `/api/v1/events` | Submit a validated event |
| GET | `/api/v1/events` | List permitted, sanitised events |
| GET | `/api/v1/alerts` | Filter alerts by module, severity, status and time |
| GET | `/api/v1/alerts/{alert_id}` | View one tenant-scoped alert |
| POST | `/api/v1/alerts/{alert_id}/feedback` | Record analyst label / feedback |
| POST | `/api/v1/alerts/{alert_id}/assign` | Assign an alert with permission check |
| POST | `/api/v1/alerts/{alert_id}/status` | Change status and record audit event |
| GET | `/api/v1/cases/{case_id}` | View case details |
| POST | `/api/v1/cases/{case_id}/notes` | Add a case note |
| GET | `/api/v1/reports/metrics` | Return scoped metrics and methodology metadata |
| GET | `/health/live` | Liveness only |
| GET | `/health/ready` | Readiness without sensitive topology or secrets |

## 3. Alert response example

```json
{
  "alert_id": "alrt_demo_000091",
  "module": "banking",
  "event_ref": "evt_demo_000001",
  "risk_score": 72,
  "score_type": "priority_score_not_probability",
  "severity": "high",
  "status": "new",
  "findings": [
    {
      "rule_id": "BANK-VELOCITY-001",
      "rule_version": "1.0.0",
      "reason": "Event frequency exceeded the configured demo threshold",
      "evidence_refs": ["evt_demo_000001"]
    }
  ],
  "needs_human_review": true,
  "detector_version": "banking-rules-1.0.0",
  "limitations": ["Synthetic demo data; not a customer-calibrated model"]
}
```

## 4. Feedback payload

```json
{
  "label": "false_positive",
  "comment": "Synthetic benign test case for threshold validation"
}
```

Allowed feedback labels should include at least `true_positive`, `false_positive`, `inconclusive` and `needs_more_information`. Do not treat analyst feedback as verified ground truth without an appropriate review process.

## 5. API security requirements

- Authentication on all non-health endpoints.
- Tenant ID derived from trusted authentication context.
- Object-level and function-level authorisation.
- Pagination with bounded page sizes.
- Rate limiting per tenant and credential.
- Request size limits and schema validation.
- Idempotency for event ingestion.
- Audit on high-impact changes.
- Consistent error responses that do not reveal stack traces, secret values or record existence across tenants.
- Versioned API and documented deprecation policy.

## 6. Error shape

```json
{
  "error": {
    "code": "VALIDATION_ERROR",
    "message": "The event payload did not match the required schema.",
    "request_id": "req_demo_001"
  }
}
```