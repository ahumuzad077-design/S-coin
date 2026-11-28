# Enterprise Shield v1

## Scope

Enterprise Shield is an evaluation-stage decision-support module for business email compromise (BEC), supplier impersonation, invoice anomalies, payment-instruction changes and employee-reported suspicious communications. It runs on minimised, structured events; it does not ingest raw mailbox content or execute files.

It is not an accounts-payable control, payment approval service, ERP connector, identity provider or production fraud decision engine. It does not edit vendor records, change bank details, approve/reject invoices, initiate payments or suspend employee access.

## Supported event types

- `enterprise.invoice_change` — invoice or associated vendor/payment details changed.
- `enterprise.identity_activity` — minimised identity/access events relevant to account takeover or BEC.
- `enterprise.vendor_change_requested` — a vendor or contact change request has been reported by an approved upstream system.
- `enterprise.payment_instruction_changed` — a payment destination or instruction change has been reported.
- `enterprise.employee_reported_threat` — an employee reports a suspicious email, message, invoice request or vendor communication.

The source system must submit only the categorical signals and opaque references it is authorised to process. The event API rejects non-allowlisted attributes and direct credentials or personal identifiers. Use opaque token-style values for `vendor_ref`, `invoice_ref`, `payment_instruction_ref`, `payee_ref` and `subject_ref`.

Do not submit raw email bodies, sender/employee addresses, names, account numbers, bank details, passwords, PINs, OTPs, attachment bytes or full invoice documents. Boolean indicators such as `sender_domain_mismatch` and `out_of_band_verification` are upstream assertions; FraudShield does not independently verify the underlying mailbox, supplier identity or payment details.

## Detection rules

| Finding code | Signal | Review meaning |
|---|---|---|
| `ENT_BANK_DETAIL_CHANGE` | Bank/payment details changed | Independently verify using a known supplier contact |
| `ENT_PAYEE_CHANGE` | Payee changed | Confirm the intended payee through the approved process |
| `ENT_NEW_OR_UNAPPROVED_VENDOR` | New/recent/unapproved vendor | Verify onboarding and business purpose |
| `ENT_VENDOR_CONTACT_CHANGE` | Vendor contact changed | Check against previously verified supplier records |
| `ENT_SUPPLIER_DOMAIN_MISMATCH` | Supplier domain does not match approved record | Investigate possible impersonation |
| `ENT_REQUEST_SENDER_MISMATCH` | Sender mismatch reported by upstream control | Verify via an independent channel |
| `ENT_NO_OUT_OF_BAND_VERIFICATION` | Payee or bank change without independent verification | Do not rely on the change request itself |
| `ENT_APPROVAL_CHAIN_CHANGED` | Approval chain changed | Confirm policy-compliant authorisation |
| `ENT_POSSIBLE_DUPLICATE_INVOICE` | Duplicate invoice count reaches configured threshold | Compare invoice identity and prior payment records |
| `ENT_IDENTITY_FAILED_LOGIN_BURST` | Repeated failed logins | Review account activity |
| `ENT_PRIVILEGE_ROLE_CHANGE` | Role change reported | Verify the administrator and change request |
| `ENT_PRIVILEGED_ACCESS` | Privileged access reported | Check an approved change/support request |
| `ENT_REPORTED_CREDENTIAL_REQUEST` | Employee reports a credential/access-code request | Never disclose secrets or one-time codes |
| `ENT_REPORTED_LOOKALIKE_DOMAIN` | Employee reports a lookalike domain | Check with approved domain intelligence |
| `ENT_REPORTED_URGENT_PAYMENT` | Employee reports urgent payment pressure | Verify independently before any business action |

Additional findings cover reply-to mismatch, unexpected attachments, suspicious links and invoice/payment urgency.

The default new-vendor age threshold is 30 days, the duplicate-invoice review threshold is two reported matches, and the identity failed-login review threshold is five attempts. These are deterministic evaluation defaults, not customer-calibrated thresholds. An absolute invoice-value threshold is deliberately not applied by default; configure and validate institution-specific rules before using amount as a decision factor. No currency conversion is guessed.

## Example events

### Vendor bank-detail change

```json
{
  "event_id": "6a5f1a2a-7d3c-4df1-aea0-f79a5fb250f1",
  "event_type": "enterprise.vendor_change_requested",
  "occurred_at": "2026-11-08T08:00:00Z",
  "source": "synthetic-ap-feed",
  "subject_ref": "opaque-procurement-case-001",
  "attributes": {
    "vendor_ref": "opaque-vendor-token-0001",
    "payment_instruction_ref": "opaque-payment-change-001",
    "vendor_age_days": 4,
    "new_vendor": true,
    "bank_detail_changed": true,
    "out_of_band_verification": false,
    "approval_chain_changed": true,
    "sender_domain_mismatch": true,
    "request_channel": "email"
  }
}
```

### Employee-reported suspicious communication

```json
{
  "event_id": "6a5f1a2a-7d3c-4df1-aea0-f79a5fb250f2",
  "event_type": "enterprise.employee_reported_threat",
  "occurred_at": "2026-11-08T08:05:00Z",
  "source": "synthetic-employee-report",
  "subject_ref": "opaque-report-subject-0001",
  "attributes": {
    "report_category": "bec",
    "reported_channel": "email",
    "urgent_payment_request": true,
    "credential_request": false,
    "sender_domain_mismatch": true,
    "reply_to_mismatch": true,
    "lookalike_domain": true,
    "unexpected_attachment": false,
    "suspicious_link_count": 1
  }
}
```

The values are synthetic examples only. Use fresh UUIDs and opaque references when testing.

## API and entitlement

- `POST /api/v1/events` — submit a minimised Enterprise Shield event.
- `GET /api/v1/assessments/{event_id}/enterprise` — retrieve the tenant-scoped assessment.
- `GET /api/v1/alerts` and `GET /api/v1/alerts/{alert_id}/investigation` — review findings through the existing investigator workflow.
- `GET /api/v1/modules` — inspect module entitlements and supported event types.

New evaluation tenants receive the Enterprise Shield entitlement. For an existing tenant, a local operator can enable it:

```bash
python scripts/enable_enterprise_module.py --tenant-id demo-company --actor-id local-operator
```

Use the same `FRAUDSTOP_DB` setting as the application server. The enablement action is written to the tenant audit history.

## Human-review boundary and limitations

Every assessment requires human review. A score is an operational priority score, not a probability of fraud. A legitimate supplier update, employee access event or urgent invoice can trigger a signal. Analysts must check original records in the institution's approved systems, confirm the source and follow existing dual-control and payment-verification procedures.

No mailbox is connected, no links are fetched, no attachments are opened, and no raw email or invoice is retained by this module. There is no live ERP/accounts-payable integration, vendor-master lookup, email security gateway, threat-intelligence feed or external identity provider. No production accuracy, latency SLA, certification, regulatory approval or customer deployment is claimed.

Before a real pilot, agree event provenance, lawful purpose, data minimisation, retention, vendor verification procedures, access governance, integration controls, security review and independent validation with the institution.
