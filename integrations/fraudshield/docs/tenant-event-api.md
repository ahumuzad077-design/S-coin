# Tenant-scoped evaluation event API

## Status and boundaries

This API is for controlled development and institutional evaluation only. It is not a payment-switch integration, fraud-prevention production service, regulator approval or shared national fraud network. A separate signed Bank Integration Gateway v1 is available as an adapter boundary; it is not a live bank connection or a prebuilt vendor-specific core-banking driver.

Events are stored in separate tenant-scoped SQLite tables. Banking events are routed through the deterministic Banking Shield rules for tenants with the development entitlement. Assessments are persisted; an alert is created when one or more findings are returned. The API does not populate the legacy transaction dashboard, block payments, freeze accounts or contact customers.

Only events that contain approved, minimised fields for their event type are accepted. `subject_ref` must be an opaque token-style reference. Do not submit account numbers, phone numbers, national IDs, passwords, PINs, OTPs, customer names or raw transaction extracts.

## Create an evaluation tenant and key

Run this locally from the repository root:

```bash
python scripts/provision_tenant.py \
  --tenant-id bank-alpha-eval \
  --display-name "Bank Alpha Evaluation" \
  --actor-id named-integration-operator \
  --role analyst \
  --label "time-limited technical evaluation" \
  --expires-at 2026-12-01T12:00:00Z
```

The tool prints a credential ID and an `fs_eval_` bearer key once. Save the key in a secret manager or other approved private store. Never commit it or send it in email/chat. The database stores only its SHA-256 hash. Keys expire after 30 days by default; use `--expires-at` to set a shorter or different future expiry. Revoke a key locally with `python scripts/revoke_tenant_key.py --credential-id CREDENTIAL_ID`. No public credential-issuance or revocation endpoint exists.

Roles are `platform_admin`, `tenant_admin`, `analyst`, `auditor` and `evaluator`. Analysts can ingest and read their tenant's event records. Auditors and evaluators are read-only. This permission model is a development primitive and is not a substitute for bank identity-provider integration, MFA or privileged-access governance.

Set `FRAUDSTOP_DB` to the intended local database file before creating the tenant and starting the app. The provisioning tool and application must use the same database path.

## Use the evaluation console

After starting the app locally, open <http://127.0.0.1:8000/evaluation>. Paste the one-time `fs_eval_` key into the password field and connect. The page keeps the key in memory only; refreshing the page clears it. The console can submit five fabricated scenarios, list tenant alerts, display versioned findings and record analyst feedback. It never sends an account or payment action.

## Submit a synthetic event

Start the application locally, then use a test payload such as:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/events \
  -H "Authorization: Bearer fs_eval_REPLACE_WITH_YOUR_KEY" \
  -H "Content-Type: application/json" \
  -d '{
    "event_id": "6a5f1a2a-7d3c-4df1-aea0-f79a5fb250f1",
    "event_type": "banking.transaction",
    "occurred_at": "2026-11-07T10:00:00Z",
    "source": "synthetic-test",
    "subject_ref": "opaque-subject-001",
    "attributes": {
      "amount_minor": 250000,
      "currency": "UGX",
      "velocity_1h": 2,
      "new_beneficiary": false,
      "device_shared": false,
      "geo_mismatch": false
    }
  }'
```

A new event returns HTTP 202. Repeating the identical payload with the same tenant and event ID returns HTTP 200 and a duplicate status. Reusing the same event ID in one tenant with a different payload returns HTTP 409. A different tenant has an independent event namespace and cannot retrieve the first tenant's data.

## Read assessments and alerts

An accepted banking event receives an assessment containing its operational priority score, severity, detector version, findings and explanation. When findings exist, the assessment also references a new alert. Retrieve them with:

```bash
curl http://127.0.0.1:8000/api/v1/assessments/EVENT_UUID \
  -H "Authorization: Bearer fs_eval_REPLACE_WITH_YOUR_KEY"
```

```bash
curl http://127.0.0.1:8000/api/v1/alerts \
  -H "Authorization: Bearer fs_eval_REPLACE_WITH_YOUR_KEY"
```

An analyst can record feedback such as `true_positive`, `false_positive`, `inconclusive` or `needs_more_information`. Feedback is audited and does not trigger an account or payment action. Read-only evaluators can inspect alerts but cannot submit feedback.

## Read events

```bash
curl http://127.0.0.1:8000/api/v1/events \
  -H "Authorization: Bearer fs_eval_REPLACE_WITH_YOUR_KEY"
```

```bash
curl http://127.0.0.1:8000/api/v1/events/6a5f1a2a-7d3c-4df1-aea0-f79a5fb250f1 \
  -H "Authorization: Bearer fs_eval_REPLACE_WITH_YOUR_KEY"
```

The server derives tenant identity from the credential. A client-supplied tenant ID is rejected. Missing records and records owned by another tenant both return HTTP 404.

## Approved event fields

The API uses the event-type allowlists in `app/models/ensemble.py`. For the current Banking Shield events:

- `banking.transaction`: `amount_minor`, `currency`, `channel`, `new_beneficiary`, `velocity`, `velocity_1h`, `device_shared`, `geo_mismatch`, `merchant_category`, `merchant_country`, `beneficiary_age_hours`, `source_account_ref`, `destination_account_ref`, `beneficiary_ref`, `device_ref`, `session_ref`, `agent_ref`, `merchant_ref`.
- `banking.account_activity`: `login_failed_count`, `new_device`, `geo_mismatch`, `password_reset_age_hours`, `session_age_seconds`, `mfa_result`, `privileged_action`, `device_ref`, `session_ref`.
- `telecom.mobile_money`: `amount_minor`, `currency`, `transaction_channel`, `velocity_1h`, `sim_age_hours`, `device_changed`, `recipient_age_hours`, `wallet_sender_ref`, `wallet_receiver_ref`, `beneficiary_ref`, `device_ref`, `agent_ref`.

Graph reference fields must be opaque token-style values. The graph tables store tenant/type-scoped SHA-256 pseudonyms rather than the supplied reference strings. The event record itself retains the minimised payload for evaluation; it is not a production data-retention design.

Amounts are represented in the source currency's smallest ISO 4217 unit. Currency-specific policy thresholds must be configured explicitly; the initial Banking Shield rules only have a default UGX threshold.

## Explainable Investigator

See [Explainable Investigator v1](explainable-investigator-v1.md) for the case evidence bundle, note and status endpoints, case workflow and decision boundaries.

## Fraud Intelligence Sharing

See [Fraud Intelligence Sharing v1](fraud-intelligence-sharing-v1.md) for membership, HMAC reference handling, multi-institution corroboration, approvals, query and revocation endpoints.

## Phishing Shield analysis

Raw URL and email submissions use dedicated routes; do not send raw phishing content through the generic event API.

- `POST /api/v1/phishing/url/analyse` accepts an absolute HTTP/HTTPS URL and stores only derived structure signals. It does not perform DNS, open a socket or fetch the URL.
- `POST /api/v1/phishing/email/analyse` accepts a bounded RFC-style `.eml` sample. It reads headers and bounded plain text, counts attachments by MIME metadata and extracts links as strings. It does not render HTML, fetch links, extract attachment bytes or execute attachments.
- `GET /api/v1/assessments/{event_id}/phishing` retrieves the tenant-scoped assessment.
- `GET/POST/DELETE /api/v1/phishing/protected-domains` manage a tenant's protected-domain list. Only a tenant administrator may add or remove domains.

The raw submitted URL/email is not saved in the event store. Derived features, event metadata and findings are saved for the authenticated tenant's investigation. Configure production proxies and telemetry not to capture request bodies. The generic `POST /api/v1/events` endpoint rejects phishing event types; only the dedicated server-side parser can create those derived assessments.

See [Phishing Shield v1](phishing-shield-v1.md) for the full event, privacy and detector contract.

## Bank Integration Gateway

For an institution-side adapter that needs signed event delivery, use [Bank Integration Gateway v1](bank-integration-gateway-v1.md). It binds each connector to one tenant, derives event source identity on the server, verifies HMAC-SHA256 over the HTTP method, path, timestamp, nonce and exact raw body, applies a five-minute timestamp window, rejects replayed nonces, limits bodies to 32 KiB and reuses the existing event minimisation rules and event-ID idempotency. Connector secrets are injected through the runtime secret manager; they are never returned by the API or persisted in the application database. Connector inventory and revocation require tenant integration-management permission.

## Known limitations before a bank pilot

- Local SQLite persistence is not high-availability bank infrastructure.
- No production identity provider, MFA, API-key rotation service or tenant-administration UI exists.
- No per-credential rate limiting or quota service exists yet.
- Audit events are append-oriented in the application but are not cryptographically tamper-evident.
- No named core-banking, RTGS, ACH or mobile-money vendor adapter or live institutional connection is included; a participating institution must build and approve its own adapter.
- Graph and rule thresholds are deterministic evaluation heuristics, not trained or calibrated fraud probabilities.
- No external penetration test, independent validation, regulatory approval or bank security assessment is claimed.

Before real data or a live pilot, complete security and privacy review, data-sharing agreements, deployment isolation, key lifecycle management, monitoring, rate limits, retention, recovery tests and independent validation with the participating institution.

## Enterprise Shield

Enterprise Shield analyses minimised enterprise events through the tenant-scoped `POST /api/v1/events` endpoint. It supports invoice changes, identity activity, vendor-change requests, payment-instruction changes and employee-reported threat reports. It can flag bank-detail or payee changes, new or previously unapproved vendors, duplicate invoice counts, changed approval chains, missing out-of-band verification, sender/reply-to mismatch, lookalike-domain reports, urgent payment requests and credential-request indicators.

The event contract accepts only the explicitly allowlisted structured fields. Use opaque token-style references for vendor, invoice, payee and payment-instruction references. Do not submit supplier bank account details, employee names, email addresses, raw email/message bodies, credentials, attachment bytes or customer data. An employee report should contain the categorical indicators and a reference to evidence held in the institution's own approved system; the raw message is not needed by this evaluation module.

Enterprise assessments are returned as `enterprise_assessment` on ingestion and can be retrieved with `GET /api/v1/assessments/{event_id}/enterprise`. Tenant entitlements are visible through `GET /api/v1/modules`. New evaluation tenants receive Enterprise Shield; an existing tenant can be enabled by an authorised local operator with:

```bash
python scripts/enable_enterprise_module.py --tenant-id demo-company --actor-id local-operator
```

The module produces deterministic operational priority scores and findings, not calibrated probabilities or verified fraud determinations. It does not change vendor records, bank details, invoice approvals, payment instructions or account permissions. Every result requires human investigation. See [Enterprise Shield v1](enterprise-shield-v1.md).


## Location and repeated-activity signals

For a banking transaction, the bank adapter may supply two minimised context signals:

- `geo_mismatch` is a boolean produced by the bank's authorised risk/context service. It indicates whether the current transaction's location context differs from the bank's recent baseline. Fraud Shield consumes this signal; it does not independently geolocate the customer. Do not send raw GPS coordinates, exact addresses, IP addresses or location history. A missing value is unknown and is recorded as a limitation, not treated as a clean location.
- `velocity_1h` is a non-negative count calculated by the bank for the same bank-defined customer/account scope over the preceding one-hour window. It is a repeated-activity signal, not a duplicate-event detector. The source adapter must use a consistent counting convention and must not send a bank-wide aggregate.

Keep these three cases separate:

1. **Transport retry of the same event:** retain the same tenant-scoped `event_id` and the identical business payload. Fraud Shield returns a duplicate response rather than creating a second event.
2. **Reused event ID with changed content:** Fraud Shield rejects it with HTTP 409. Do not change the business payload while retrying an event.
3. **A distinct transaction or repeated activity:** use a new event ID for the new source transaction and provide the bank-computed `velocity_1h` context. Fraud Shield does not infer that two different event IDs represent the same real-world payment merely because their amounts or recipients look similar.

These signals contribute to an explainable review score; they do not prove fraud and do not automatically approve, decline, delay or reverse a bank payment. Missing context must remain distinguishable from an explicitly supplied `false`.
