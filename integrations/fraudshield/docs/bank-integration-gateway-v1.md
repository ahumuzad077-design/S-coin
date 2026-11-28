# Bank Integration Gateway v1

## Status and operating boundary

The gateway is a signed, tenant-bound event-ingress adapter for controlled integration testing. It is not a prebuilt connector for a named core-banking product, does not have access to a bank's network, and is not a live connection to any bank, payment switch or mobile-money provider.

A participating institution must build or approve an adapter on its side. That adapter maps its own source events into the FraudShield minimised event envelope and signs the exact request bytes. The gateway does not accept raw database extracts, customer profiles, credentials, PINs, OTPs or card/account numbers.

The gateway ingests a minimised event, runs the deterministic Banking Shield assessment synchronously, commits the event and assessment to the tenant's database file, and returns the assessment to the bank adapter. A bank may use that response as an input to its own pre-posting payment policy, but Fraud Shield does not authorise, delay, reject, reverse or block a transaction, freeze an account, or contact a customer.

The signed gateway applies a **186 ms application-side processing deadline** (14 ms headroom inside the 200 ms service objective). Connector lookup, request-body receipt, nonce/quota reservation, risk assessment, event persistence, audit recording and assessment retrieval count toward this deadline. Database and assessment work runs in a bounded worker pool. If the deadline expires, worker capacity is exhausted, or storage cannot commit, the gateway returns HTTP 503 with `risk_assessment: null`, a generic error code and `transaction_action: REVIEW_OR_RETRY_PER_BANK_POLICY`. It does not return a partial score, transaction attributes, tenant details, SQL errors, internal paths or submitted secrets. A timeout is never interpreted as a low-risk result or an approval.

A worker already writing when the HTTP deadline expires is not forcibly interrupted mid-transaction. It may finish committing the event after the bank receives the generic timeout response. A retry must keep the same `event_id` and exact business payload but use a fresh nonce and timestamp; tenant-scoped event-ID idempotency prevents a second ledger event if the original write committed. The bank must reconcile the event ID and apply its own fail-closed/manual-review policy before completing a payment decision. This is an application response deadline, not a 200 ms end-to-end network or bank-core SLA; representative peak-load p50/p95/p99 and bank-side round-trip tests are still required.

For tenants admitted to the bank onboarding sandbox or approved stage, banking transaction and account-activity events also write a network-analysis job to the durable outbox in the same transaction as the event. Banking risk assessment remains synchronous; relationship and graph-pattern analysis runs in the background. The gateway response reports `network_analysis_status: deferred_background` and does not wait for graph analysis. Non-onboarded evaluation tenants retain synchronous network-analysis behavior.

## Simpler bank adapter API key option

For institutions that prefer a straightforward bearer-key integration, sandbox bank administrators can generate a dedicated `fs_adapter_...` key in the Bank Developer Portal. It calls `POST /api/v1/events` rather than the HMAC-signed connector endpoint described in this document.

This key is tenant-bound, restricted to `event:ingest` and `event:analyse`, tied to one source-system identifier, and limited to `banking.transaction` and `banking.account_activity`. Its source identity is supplied by the server, not trusted from the event body. It cannot read alerts, list events, manage credentials or administer the tenant. The raw key is shown once and only its hash is stored.

Use [Bank Adapter API Key v1](bank-adapter-api-key-v1.md) for the one-click portal flow, request contract, retries, and runnable synthetic example. The bearer-key path and HMAC-signed gateway are separate authentication options; an `fs_adapter_...` key does not authenticate to the HMAC connector route.

## What is implemented

- Per-connector registration bound to one existing active tenant.
- Separate per-connector HMAC-SHA256 secrets injected from the runtime secret manager.
- Signed method, path, timestamp, nonce and raw-body canonicalisation.
- Constant-time signature comparison.
- Five-minute timestamp freshness window.
- One-time nonce storage and replay rejection.
- 32 KiB request-body limit and JSON-only content type.
- Server-derived tenant and source-system identity; client body cannot set either.
- Per-connector banking-event allowlist.
- Existing event schema and minimised feature allowlists are reused.
- Existing tenant event-ID idempotency remains in force.
- Tenant-admin connector listing and revocation, with audit records.
- One-time secret printed only by the local provisioning command; secret values are never written to the application database.
- Authenticated, bank-tenant-wide fixed-window rate limits and UTC daily quotas shared by every active connector for that institution.
- Atomic nonce and quota reservation in one SQLite transaction; rejected over-limit requests do not consume a nonce or quota unit.

## Two credential types — do not confuse them

The bank portal exposes two separate credential workflows:

1. **Tenant API key (\`fs_eval_...\`)** — issued to a named bank service account or user through the bank tenant's credential controls. It authenticates that caller to tenant-scoped Fraud Shield APIs according to its role and permissions. It is not the HMAC key used by the signed bank event-ingress endpoint.
2. **Connector HMAC secret** — unique to one registered connector and used only by the bank-approved adapter to sign requests to \`POST /api/v1/gateway/{connector_id}/events\`. It is not a bearer token and must not be placed in browser JavaScript or used as a general tenant API key.

The bank-side workflow is:

1. The institution is created and admitted to the sandbox by authorized Fraud Shield platform operations.
2. A named bank tenant administrator receives an initial one-time tenant API key through an approved secure credential-transfer channel, signs in to \`/bank-portal\`, and creates separate restricted tenant API credentials for its service accounts as needed.
3. The bank administrator submits connector metadata in the portal: connector ID, source-system identifier and permitted banking event types.
4. Fraud Shield platform operations reviews the request. Approval changes it to \`approved_pending_provisioning\`; it does **not** activate a connector or issue an HMAC secret.
5. An authorized operator provisions the connector using the local provisioning command below, then injects its one-time HMAC secret into the sandbox runtime secret manager. The bank's authorized adapter operator receives the HMAC secret through the institution's approved secure key-exchange process.
6. The adapter signs minimized event envelopes and sends them over HTTPS. The bank can list connector requests and tenant API credentials in its portal; connector HMAC secret values are never returned by the portal API.

This separation prevents a portal user from minting an active ingress secret without the platform provisioning and runtime secret-management controls. Self-service HMAC issuance is not implemented in this evaluation release.

## Provision a connector

Create the tenant first using the existing local tenant-provisioning process. Then run:

```bash
python scripts/provision_gateway_connector.py \
  --tenant-id demo-bank-alpha \
  --connector-id demo-bank-alpha-core \
  --source-system corebanking.adapter1 \
  --actor-id named-platform-operator \
  --validity-days 90
```

The command uses the same `FRAUDSTOP_DB` path as the application. New connectors receive a 90-day lease by default. Set `FRAUDSHIELD_GATEWAY_CONNECTOR_TTL_DAYS` to choose a deployment default, or use `--validity-days` for one connector (1–365 days). The command prints the expiry timestamp, a one-time secret and the exact environment-variable name. Copy the secret into the deployment's secret manager, for example:

```text
FRAUDSHIELD_GATEWAY_SECRET_DEMO_BANK_ALPHA_CORE=<one-time-secret>
```

Do not place the value in source control, the frontend, a normal configuration file, email or chat. The local command does not transmit the secret to the hosting provider. The operator must configure it in the authorised runtime secret manager. If the value is lost or exposed, revoke the connector immediately. A controlled overlapping-key rotation procedure is described below; the platform does not rotate keys automatically.

## Connector lease expiry and renewal

Every connector registered after the expiry-policy release receives an explicit lease. The default sandbox lifetime is 90 days and can be configured from 1 to 365 days. The expiry timestamp is stored as connector metadata; the HMAC secret remains in the runtime secret manager and is never stored in the database.

At expiry, the gateway refuses the connector at lookup and rechecks the lease inside atomic nonce/quota reservation. The request is rejected with the normal generic connector-authentication failure; no transaction is accepted. The Bank Developer Portal shows the expiry to that bank's tenant administrator, while the platform operations portal shows the cross-bank expiry inventory.

A platform administrator may renew an active or expired connector from the platform portal after checking that the bank integration is still authorised. Renewal is audited and starts a new validity period from the renewal time. A revoked connector cannot be renewed. Renewal changes only the connector lease; it does **not** change, rotate, replace or redisplay the HMAC secret. Rotate secrets separately using the controlled overlap procedure below.

Connectors registered before this policy was introduced have no expiry metadata and are not automatically interrupted. They appear as "no expiry recorded" in the platform inventory; platform operations should review and renew them to place them on a managed lease.

## Rotate a connector secret

Legacy connectors that have not yet been fingerprint-tracked continue to authenticate with the primary runtime secret only. An untracked `_NEXT` value is not accepted. The first controlled rotation adopts the current primary secret as key version 1 and records its fingerprint before a candidate can be used.

The gateway supports one fingerprint-bound replacement key at a time. It reads two runtime slots:

- Primary: `FRAUDSHIELD_GATEWAY_SECRET_<CONNECTOR_ID>`
- Temporary candidate: `FRAUDSHIELD_GATEWAY_SECRET_<CONNECTOR_ID>_NEXT`

The default overlap is 24 hours. A named platform operator may choose a shorter or longer period between 5 minutes and 24 hours. The API gateway accepts the primary and candidate only when their SHA-256 fingerprints match the recorded key versions and the candidate's overlap has not expired.

Prepare a replacement locally in a secured operator environment where the current primary secret is available as an environment variable. The command persists the candidate fingerprint, version number, overlap expiry and an audit entry before printing the candidate:

```bash
export FRAUDSHIELD_GATEWAY_SECRET_DEMO_BANK_ALPHA_CORE="<current-primary-secret>"
python scripts/prepare_gateway_secret_rotation.py \
  --connector-id demo-bank-alpha-core \
  --actor-id named-platform-operator \
  --overlap-minutes 1440
```

The command prints a one-time candidate and the exact `_NEXT` variable name. It does not change the host secret manager or deliver the candidate to the bank.

1. Add the candidate to the connector's `_NEXT` slot in the authorized runtime secret manager. Keep the current primary secret unchanged.
2. Deliver the candidate to the bank's named adapter operator through the institution-approved secure key-exchange channel. The bank switches its adapter to the candidate.
3. Send a signed sandbox test event and confirm that it is accepted. During the approved overlap, both the recorded primary version and the fingerprint-matched candidate version are accepted. The portal shows the active key version and overlap expiry, but never displays secret values or fingerprints.
4. Promote the candidate to the primary runtime slot, but keep `_NEXT` populated with the same candidate value. Reload/restart the gateway runtime so it sees the promoted primary while rotation metadata is still pending.
5. In a secured operator process with the promoted primary value available—and with the same candidate still present in `_NEXT`—finalize the rotation:

```bash
export FRAUDSHIELD_GATEWAY_SECRET_DEMO_BANK_ALPHA_CORE="<promoted-primary-secret>"
python scripts/finalize_gateway_secret_rotation.py \
  --connector-id demo-bank-alpha-core \
  --actor-id named-platform-operator
```

The finalizer verifies that the runtime primary matches the pending candidate fingerprint, advances the active key version, clears pending rotation metadata and audits retirement of the previous version. Only after finalization succeeds, remove `_NEXT` and reload/restart the gateway again. This order avoids removing the candidate slot before the database has recorded it as the active version. Old-key signatures are no longer accepted after finalization; the finalizer never prints or returns a secret value.

The same lifecycle is available in the authenticated platform operations portal. Use `POST /api/v1/platform/gateway-connectors/{connector_id}/rotate` with `overlap_minutes` (5–1440) and a required review note to issue the candidate once. The response is `no-store` and includes the candidate plus the exact `_NEXT` variable. After bank-side signed sandbox validation, place the candidate in both primary and `_NEXT` slots, reload the gateway, then use `POST /api/v1/platform/gateway-connectors/{connector_id}/rotation/finalize` with `bank_adapter_confirmed: true` and a review note. The API verifies that both runtime values are the same candidate before calling the same fingerprint-checked finalizer. Remove `_NEXT` only after the portal confirms finalisation. The portal never displays an existing key again.

If the overlap expires before finalization, the candidate stops authenticating. Prepare a fresh candidate rather than extending an expired key. Only one pending replacement is allowed per connector. Do not use overlap for a suspected compromise: revoke the connector immediately, remove both runtime slots, and follow the institution's incident and re-provisioning procedure. These commands manage fingerprint metadata and one-time operator output; they do not integrate with a cloud KMS or automatically update the hosting provider's secret manager.

## Request authentication

Send:

- `X-FraudShield-Timestamp`: Unix epoch seconds as a 10- or 11-digit string.
- `X-FraudShield-Nonce`: a fresh random base64url/URL-safe nonce of 16–128 characters.
- `X-FraudShield-Signature`: `v1=<lowercase-hex-HMAC-SHA256>`.
- `Content-Type: application/json`.

Query strings are rejected with HTTP 400; unsigned query parameters are not accepted on signed gateway requests. The exact UTF-8 signing input is:

```text
UPPERCASE_HTTP_METHOD
REQUEST_PATH
UNIX_TIMESTAMP
NONCE
<exact raw HTTP body bytes>
```

Each line is separated by a single LF byte (`\n`). There is one LF after the nonce before the exact raw body. Do not parse and re-serialise the JSON after signing. Query strings are not part of a gateway request; use the exact path sent in the request.

Python signing example:

```python
import hashlib
import hmac
import secrets
import time

method = "POST"
path = "/api/v1/gateway/demo-bank-alpha-core/events"
timestamp = str(int(time.time()))
nonce = secrets.token_urlsafe(24)
body = b'{"event_id":"6d401f39-40b4-4a5c-a34a-dc04a1ab7eaa","event_type":"banking.transaction","occurred_at":"2026-11-08T08:00:00Z","subject_ref":"opaque-customer-ref-001","attributes":{"amount_minor":250000,"currency":"UGX","new_beneficiary":false,"velocity_1h":1}}'
canonical = (
    method.encode() + b"\n" + path.encode() + b"\n" +
    timestamp.encode() + b"\n" + nonce.encode() + b"\n" + body
)
signature = "v1=" + hmac.new(
    CONNECTOR_SECRET.encode(), canonical, hashlib.sha256
).hexdigest()
```

Submit the exact same `body` bytes used in `canonical`.

## Event contract

Endpoint:

```text
POST /api/v1/gateway/{connector_id}/events
```

Example JSON body (tenant and source are deliberately omitted):

```json
{
  "event_id": "6d401f39-40b4-4a5c-a34a-dc04a1ab7eaa",
  "event_type": "banking.transaction",
  "occurred_at": "2026-11-08T08:00:00Z",
  "subject_ref": "opaque-customer-ref-001",
  "correlation_id": null,
  "attributes": {
    "amount_minor": 250000,
    "currency": "UGX",
    "new_beneficiary": false,
    "velocity_1h": 1,
    "device_shared": false,
    "geo_mismatch": false
  }
}
```

Supported event types in v1 are `banking.transaction` and `banking.account_activity`. The connector's configured `source_system` and registered tenant ID are applied by the server. Body fields such as `tenant_id` and `source` are rejected. Event-specific attributes must be in the allowlist in `app/models/ensemble.py`; all opaque references must be token-style values created under the institution's approved tokenisation process.

Use ISO 4217 currency codes and amounts in the currency's smallest unit, as described in the tenant event API guide. Do not send personal data or reversible identifiers. A pseudonymous token is not automatically anonymous; the institution remains responsible for lawful processing, tokenisation, purpose limitation and retention.

## Retry and response semantics

- `202 Accepted`: new event was accepted.
- `200 OK`: the same tenant event ID and payload was already accepted. Use a **fresh nonce** for a retry; the same nonce is rejected.
- `401 Unauthorized`: connector is unknown/inactive, timestamp is stale, or signature validation failed.
- `409 Conflict`: nonce replay, or an event ID already exists with a different payload.
- `413 Payload Too Large`: body exceeds 32 KiB.
- `415 Unsupported Media Type`: content type is not JSON.
- `422 Unprocessable Entity`: invalid event, disallowed event type or unapproved attributes.
- `429 Too Many Requests`: the bank tenant has reached its configured UTC-minute rate or UTC-day quota; see `Retry-After` and the response `detail.scope`.
- `503 Service Unavailable`: per-connector secret is not present, gateway limit configuration/storage is unavailable, worker capacity is exhausted, or the 186 ms screening deadline expires. Deadline/storage/capacity responses contain no partial risk assessment and instruct the bank to review or retry under its own policy.

The nonce is single-use and retained for at least 15 minutes. The timestamp must be within 300 seconds of the gateway clock. The event ID is the durable idempotency key within the tenant. A retry must preserve the event ID and exact business event payload but be signed with a new nonce and current timestamp.

## Bank-wide rate limits and quotas

The gateway applies bank-tenant-wide limits after HMAC authentication and event validation, before event ingestion. All active connectors belonging to the same tenant share the same counters; separate bank tenants have independent counters and can use different policies.

The deployment environment defines the **maximum platform ceilings**. Defaults are:

- **600 authenticated requests per fixed UTC minute**
- **100,000 authenticated requests per UTC day**

Set the ceilings in the gateway runtime environment:

```text
FRAUDSHIELD_GATEWAY_REQUESTS_PER_MINUTE=600
FRAUDSHIELD_GATEWAY_DAILY_QUOTA=100000
```

A tenant administrator with `integration:manage` can read and set that tenant's policy with a bearer credential:

```bash
curl http://127.0.0.1:8000/api/v1/gateway/limits \
  -H "Authorization: Bearer $FRAUDSHIELD_TENANT_ADMIN_KEY"

curl -X PUT http://127.0.0.1:8000/api/v1/gateway/limits \
  -H "Authorization: Bearer $FRAUDSHIELD_TENANT_ADMIN_KEY" \
  -H "Content-Type: application/json" \
  -d '{"requests_per_minute":300,"daily_quota":50000}'
```

The policy is tenant-scoped. It applies to every active connector under that bank tenant, not to other institutions. A tenant may configure values from 1 up to the current deployment ceilings; it cannot raise its limits above those ceilings. The response includes the stored policy, effective limits and platform ceilings. If an operator later lowers a deployment ceiling, effective limits are automatically clamped to the new ceiling. Every policy change records the actor, previous values, new values and platform ceilings in the tenant audit log. Invalid policy values return HTTP 422; invalid deployment ceiling configuration fails closed with HTTP 503.

Counters are incremented atomically with nonce reservation. Invalid signatures and invalid event envelopes do not consume quota. A repeated nonce returns HTTP 409. An authenticated request that is rejected by a limit returns HTTP 429 with `Retry-After`, a scope (`per_minute` or `daily`), and the applicable limit. A quota rejection does not reserve the nonce or consume a quota unit. The response on accepted events includes minute and daily remaining-count headers and a `rate_limits` object.

The minute limit uses aligned 60-second fixed windows, so traffic immediately either side of a window boundary can burst above the nominal per-minute number. The daily quota resets at 00:00 UTC. SQLite counters use a transactional write lock and are suitable for this controlled evaluation deployment only. Multiple app instances, separate hosts or container replicas must not rely on separate local SQLite files for shared enforcement. Production must use a central managed API gateway or distributed rate-limit store with institution-specific policy, observability and failure testing.

## Manage connectors

Use an existing tenant bearer credential with the `tenant_admin` role:

```bash
curl http://127.0.0.1:8000/api/v1/gateway/connectors \
  -H "Authorization: Bearer $FRAUDSHIELD_TENANT_ADMIN_KEY"
```

Revoke a connector:

```bash
curl -X POST http://127.0.0.1:8000/api/v1/gateway/connectors/demo-bank-alpha-core/revoke \
  -H "Authorization: Bearer $FRAUDSHIELD_TENANT_ADMIN_KEY"
```

Revocation invalidates the connector record immediately. Also remove its HMAC secret from the runtime secret manager. Connector secrets are not returned by any API.

## Deployment and production-readiness gates

Before a real institution is connected:

1. Agree the event contract, purposes, controller/processor roles, lawful basis, retention schedule, incident process and data-sharing terms with that institution.
2. Run behind HTTPS/TLS. Prefer mutual TLS at the institution-facing edge in addition to request signing; restrict network ingress using the bank's approved network controls.
3. Place a managed API gateway/WAF in front with centrally enforced per-institution rate limits, quotas, request-size limits, anomaly monitoring and DDoS protection. The SQLite application counters described above are evaluation controls, not a substitute for edge enforcement.
4. Replace local SQLite with an institution-approved highly available database and durable queue; test duplicate delivery, failover, back-pressure and recovery.
5. Store HMAC secrets in a secret manager/KMS, set rotation/expiry procedures, and ensure each connector has a unique secret.
6. Add production-grade metrics, trace correlation, alerting, tamper-evident audit, log redaction and retention enforcement.
7. Complete threat modelling, penetration testing, privacy review, bank security review and independent detection validation.
8. Load-test under representative volumes and formally agree latency budgets. The gateway reports per-request server processing duration and marks whether it was within 200 ms, but v1 has no 200 ms end-to-end guarantee and is not an inline transaction decision service.

The gateway has been tested with synthetic events only. No live bank credentials, feeds, approvals or external system integrations are implied by this code.


## Sandbox smoke test

After the sandbox tenant and connector have been provisioned and the connector secret has been injected into the sandbox runtime, run the synthetic signed-event check:

```bash
export FRAUDSHIELD_SANDBOX_URL="https://your-sandbox-host"
export FRAUDSHIELD_SANDBOX_CONNECTOR_ID="demo-bank-alpha-core"
export FRAUDSHIELD_GATEWAY_SECRET_DEMO_BANK_ALPHA_CORE="<sandbox-only-secret>"
export FRAUDSHIELD_SANDBOX_SECRET_ENV="FRAUDSHIELD_GATEWAY_SECRET_DEMO_BANK_ALPHA_CORE"
python scripts/smoke_test_gateway_sandbox.py
```

The script sends exactly one fabricated low-value UGX event, signs the exact request bytes using HMAC-SHA256, and checks for an accepted or idempotent response. It prints the synthetic event ID and server-reported processing time, never the secret. It refuses URLs containing `prod` or `production`; do not use this synthetic-event utility against a production environment.

For local testing, use `http://127.0.0.1:8000` and the local connector secret environment variable. A successful result proves only that this sandbox endpoint accepted one synthetic signed event. It does not prove bank-core connectivity, throughput, end-to-end latency, production security approval or fraud-detection accuracy.

## Environment separation

Until the deployment has separate sandbox and production databases, hostnames, secret stores, connector registries and access policies, treat the current gateway as **sandbox/evaluation only**. Use distinct tenant IDs, connector IDs and secret-manager entries for each environment. Do not promote a sandbox key into production. Production credentials must not be issued merely by changing a label or request parameter; production onboarding requires a separately approved environment and deployment.


## Signed bank batch ingestion

For admitted bank tenants, the signed gateway also supports a bounded batch endpoint:

```http
POST /api/v1/gateway/{connector_id}/events/batch
Content-Type: application/json
X-FraudShield-Timestamp: <unix-seconds>
X-FraudShield-Nonce: <one-time-random-nonce>
X-FraudShield-Signature: v1=<HMAC-SHA256>
```

The signature covers the exact raw request bytes, method, path, timestamp and nonce using the connector's HMAC secret, just like the single-event endpoint. The JSON body is an `events` array containing 1–25 normal minimised bank event envelopes. The request remains subject to the 32 KiB body limit. Tenant identity and source-system identity are assigned from the registered connector; they cannot be set by the bank's request body.

```json
{
  "events": [
    {
      "event_id": "6d401f39-40b4-4a5c-a34a-dc04a1ab7eaa",
      "event_type": "banking.transaction",
      "occurred_at": "2026-11-08T08:00:00Z",
      "subject_ref": "opaque-customer-ref-001",
      "attributes": {
        "amount_minor": 250000,
        "currency": "UGX",
        "new_beneficiary": false,
        "velocity_1h": 1,
        "device_shared": false,
        "geo_mismatch": false
      }
    }
  ]
}
```

Batch ingestion is limited to bank tenants admitted to the onboarding sandbox or approved stage and to banking transaction/account-activity event types explicitly allowed for that connector. It is not a generic multi-event endpoint for evaluation tenants or other product modules.

One authenticated batch request reserves one nonce and one bank-tenant quota unit. Each event keeps its own tenant-scoped `event_id` and payload hash. The gateway validates all events before storage, then writes all new event rows, Banking Shield assessments, network outbox jobs and audit records in one database transaction. Relationship/graph analysis remains deferred to the background worker; Banking Shield scoring stays synchronous. If any event ID already exists with a different payload, the whole batch is rejected with HTTP 409 and none of the new events in that batch are committed. Repeating the exact batch with the same event IDs and payloads but a fresh signed nonce returns per-event `duplicate` statuses without creating duplicate event rows.

The bank adapter SDK exposes this through `GatewayClient.submit_batch(events)`. The synthetic benchmark supports `--batch-size` from 1 to 25 (default 10); set it to 1 to measure the compatibility single-event path. A batch consumes one request quota unit, so choose the request launch rate with the institution's tenant-wide quota in mind.

The application response deadline is 186 ms, with the outer service-processing objective remaining 200 ms. The batch endpoint is intended to reduce per-event request, nonce/quota and database-transaction overhead, but the percentile target is not considered demonstrated until the synthetic concurrency test and then representative bank-side round-trip tests report p50/p95/p99. This is still a sandbox/evaluation integration path, not a production end-to-end SLA or a payment authorisation service.
