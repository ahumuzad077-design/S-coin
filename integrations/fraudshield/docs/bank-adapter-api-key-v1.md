# Bank Adapter API Key v1

## Purpose and status

Bank administrators admitted to the Fraud Shield sandbox can generate a dedicated API key for their own core-banking adapter from the Bank Developer Portal at `/bank-portal`.

This is the simplest event-ingestion path:

1. Fraud Shield platform operations admits the institution to the sandbox and supplies its initial bank-administrator credential through an approved secure channel.
2. The bank administrator signs in to `/bank-portal` and saves the bank's integration metadata.
3. In **Bank adapter API key**, the administrator enters a source identifier and key label, selects a validity period, and clicks **Generate API key**.
4. The portal displays the key once. The administrator copies it into the bank adapter's approved secret store.
5. The bank's adapter sends minimised event envelopes to `POST /api/v1/events` over HTTPS using the key as a bearer credential.

This flow is sandbox-only. It does not create a live connection to any core-banking product, and production credentials are not enabled by this release.

## What the key can and cannot do

The generated key begins with `fs_adapter_`. It is bound server-side to:

- The bank tenant that generated it.
- One configured source-system identifier, such as `temenos.transact`.
- The `event:ingest` and `event:analyse` permissions only. The second scope lets the ingestion pipeline run the bank-risk assessment for each submitted event; it does not grant access to alerts or other tenants.
- The two v1 bank event types: `banking.transaction` and `banking.account_activity`.
- A validity lease selected at generation time (90 days by default; 1–365 days).

It cannot list historical events, retrieve alerts or historical assessments, manage users, change bank integration settings, read another tenant, or administer the Fraud Shield platform. The ingest response may include the immediate assessment for the specific event submitted by that key. The source field supplied in an event is overwritten with the source identifier bound to the key, so the adapter cannot impersonate a different source by editing JSON.

The database stores a SHA-256 hash of the API key, not the plaintext key. The full value is returned only in the successful generation response, which is marked `Cache-Control: no-store`; it is not included in credential listings or audit entries. A bank administrator can revoke a key from **Active credentials**. A revoked or expired key stops authenticating. To replace a key, revoke the current active key for that source and generate a replacement.

## Request format

Endpoint:

```http
POST /api/v1/events
Authorization: Bearer fs_adapter_<one-time-secret>
Content-Type: application/json
```

Example event (synthetic values only):

```json
{
  "event_id": "6d401f39-40b4-4a5c-a34a-dc04a1ab7eaa",
  "event_type": "banking.transaction",
  "occurred_at": "2026-11-08T08:00:00Z",
  "source": "the-server-overwrites-this-value",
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

Amounts are expressed in the currency's smallest unit. References such as `subject_ref`, beneficiary and account references must be opaque tokens generated under the bank's approved tokenisation process. Never send customer names, phone numbers, PINs, OTPs, passwords, full account/card numbers, raw bank database rows, or other direct identifiers.

The server derives tenant identity and source-system identity from the API key. The caller cannot select a tenant in the request.

## Response and retry behaviour

- `202 Accepted`: the event was accepted.
- `200 OK`: the same tenant event ID and identical payload was already accepted.
- `401 Unauthorized`: the key is unknown, expired, revoked or inactive.
- `403 Forbidden`: the key lacks the permission required for the requested route.
- `409 Conflict`: the event ID was previously used with a different payload.
- `422 Unprocessable Entity`: the event is malformed, contains a disallowed field, or uses an event type not enabled for this adapter.

The event ID is the idempotency key. For a retry, preserve the same event ID and exact business payload. Do not create a new event ID simply because a network timeout occurred; first reconcile the original event ID.

The response includes `processing_ms`, `latency_target_ms` and `latency_budget_status`. These are measured application-side values, not a guaranteed end-to-end bank-core SLA. Test representative peak volumes from the bank's own environment before relying on any latency objective.

## Minimal Python example

The repository includes `examples/bank_adapter_api_key.py`. It sends one clearly synthetic event to a local or approved sandbox and requires an explicit write-confirmation flag:

```bash
export FRAUDSHIELD_BASE_URL="http://127.0.0.1:8000"
export FRAUDSHIELD_ADAPTER_API_KEY="fs_adapter_<copied-key>"
python examples/bank_adapter_api_key.py --confirm-synthetic-write
```

The example does not connect to a bank core, retrieve customer data, or print the API key. A real institution's adapter must be implemented or approved by its own technology team. That adapter obtains the required transaction event through the bank's approved read-only API, message bus or other integration boundary, maps only the permitted fields, and submits the minimised event to Fraud Shield.

## Security and operational boundary

- Keep the key in a server-side secrets manager. Do not paste it into browser JavaScript, source control, mobile apps, ordinary logs, email or screenshots.
- Use HTTPS for any remote deployment. The local HTTP example is only for loopback testing.
- Assign a different key to each adapter/source and environment. Sandbox keys must not be promoted into production.
- Revoke a key immediately if it is exposed or no longer required.
- This bearer-key path complements the separate HMAC-signed Bank Integration Gateway. Institutions requiring request signatures, nonce replay controls and connector-level quotas should use the signed gateway flow after its connector metadata has been approved and provisioned.
- Before a live bank pilot, complete the institution's architecture, privacy, legal, key-management, threat-modelling, penetration-testing, load-testing and independent detection-validation reviews.

**No bank is connected by creating an API key.** The key authenticates an already-built bank-side adapter. It does not give Fraud Shield direct access to the bank's core banking database or credentials, and it does not authorise, block, reverse or freeze payments.
