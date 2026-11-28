# Bank gateway connector request and approval workflow

## Purpose

A bank tenant administrator can submit and track a request for a signed gateway connector from the authenticated Bank Developer Portal at `/bank-portal`. Fraud Shield platform administrators can review and approve or reject the request. This is a metadata and governance workflow; it deliberately does not generate, display, distribute or store an HMAC secret.

## Bank request

The bank administrator signs in with the bank's tenant-scoped `tenant_admin` credential and submits:

```http
POST /api/v1/bank/gateway-connector-requests
Authorization: Bearer <bank-tenant-admin-key>
Content-Type: application/json
```

Example body:

```json
{
  "connector_id": "bank-alpha-core-primary",
  "label": "Primary core banking adapter",
  "source_system": "corebanking.adapter1",
  "allowed_event_types": [
    "banking.transaction",
    "banking.account_activity"
  ]
}
```

The API accepts only the two bank event types already supported by the gateway. Connector IDs are globally unique. A request is attached to the authenticated tenant; the caller cannot submit another tenant ID. Only bank tenant administrators with `integration:manage` can request or list their tenant's requests.

The tenant view is:

```http
GET /api/v1/bank/gateway-connector-requests
Authorization: Bearer <bank-tenant-admin-key>
```

The response contains metadata and review status only. It never contains an HMAC secret or API key.

## Platform review

Only an authenticated Fraud Shield `platform_admin` can inspect the cross-tenant request queue:

```http
GET /api/v1/platform/gateway-connector-requests
GET /api/v1/platform/gateway-connector-requests?status=requested
```

Approve:

```http
POST /api/v1/platform/gateway-connector-requests/{request_id}/decision
Authorization: Bearer <platform-admin-key>
Content-Type: application/json

{"decision":"approve","review_note":"Approved for controlled sandbox provisioning."}
```

Rejection uses the same endpoint with `{"decision":"reject","review_note":"..."}`. A request can be decided only once. Cross-tenant review actions are recorded in the requesting bank tenant's audit log with the named platform actor.

An approval sets the request to `approved_pending_provisioning`. This means metadata has passed the portal review; it does **not** mean that a gateway connector is registered, an HMAC secret exists, an endpoint is enabled, or any bank system is connected. Rejected requests stay visible to their owning bank with the review note.

## Bank-side connector readiness and preflight

After platform operations registers a connector and injects its primary HMAC secret into the Fraud Shield runtime environment, the bank tenant administrator can inspect the connector in the Bank Developer Portal. The portal now calls:

```http
GET /api/v1/bank/gateway-connectors
Authorization: Bearer <bank-tenant-admin-key>
```

This returns only connectors owned by the authenticated bank tenant. For each connector it reports:
- Registered connector ID, source-system identifier and allowed event types.
- Whether the corresponding Fraud Shield runtime secret is configured (boolean only; never the secret value).
- Whether a signed event has ever reached the connector, based on the gateway's last-seen record.
- A readiness state: `awaiting_runtime_secret`, `ready_for_signed_sandbox_traffic` or `revoked`.

The bank administrator can run a read-only preflight for one connector:

```http
GET /api/v1/bank/gateway-connectors/{connector_id}/preflight
Authorization: Bearer <bank-tenant-admin-key>
```

Preflight checks that the connector belongs to the authenticated tenant, the connector and tenant are active, and the matching HMAC secret is loaded by the Fraud Shield server. It creates no transaction and sends no event. It cannot prove that the bank's own adapter has the matching secret or can reach the endpoint.

Only a successful signed event from the bank-side adapter confirms that end-to-end request authentication and tenant binding work. The gateway updates `last_seen_at` after it accepts a correctly signed, tenant-bound request.

## Run the synthetic sandbox connection test

After the HMAC secret has been delivered through the bank's approved credential-exchange procedure, the bank integration team can run the sandbox-only smoke-test utility from its adapter environment. Set the sandbox origin, connector ID, and exact secret variable name. Use the same one-time connector secret held by the Fraud Shield runtime and the bank's approved adapter secret store.

**macOS/Linux**
```bash
export FRAUDSHIELD_SANDBOX_URL='https://<fraud-shield-sandbox-host>'
export FRAUDSHIELD_SANDBOX_CONNECTOR_ID='bank-alpha-core-primary'
export FRAUDSHIELD_SANDBOX_SECRET_ENV='FRAUDSHIELD_GATEWAY_SECRET_BANK_ALPHA_CORE_PRIMARY'
export FRAUDSHIELD_GATEWAY_SECRET_BANK_ALPHA_CORE_PRIMARY='<approved-sandbox-connector-secret>'
python scripts/smoke_test_gateway_sandbox.py
```

**Windows PowerShell**
```powershell
$env:FRAUDSHIELD_SANDBOX_URL = 'https://<fraud-shield-sandbox-host>'
$env:FRAUDSHIELD_SANDBOX_CONNECTOR_ID = 'bank-alpha-core-primary'
$env:FRAUDSHIELD_SANDBOX_SECRET_ENV = 'FRAUDSHIELD_GATEWAY_SECRET_BANK_ALPHA_CORE_PRIMARY'
$env:FRAUDSHIELD_GATEWAY_SECRET_BANK_ALPHA_CORE_PRIMARY = '<approved-sandbox-connector-secret>'
python scripts/smoke_test_gateway_sandbox.py
```

The utility refuses production-like hostnames, requires HTTPS for remote hosts, creates a synthetic event, signs the exact request bytes, and sends it only to the configured sandbox origin. A passing response confirms the signed event was accepted by that connector; it does not certify a production core-banking integration or prove a 200 ms end-to-end SLA. Never use a real customer transaction or customer identifier for this test.

## One-time platform provisioning after approval

An approved request can now be provisioned directly from the authenticated platform operations workspace in the Bank Developer Portal:

```http
POST /api/v1/platform/gateway-connector-requests/{request_id}/provision
Authorization: Bearer <platform-admin-key>
Content-Type: application/json

{}
```

Only a Fraud Shield `platform_admin` can call this endpoint, and only after the connector request is approved. The platform operator sees the HMAC secret once, together with the exact runtime environment-variable name. The endpoint sets `Cache-Control: no-store`, `Pragma: no-cache` and `Referrer-Policy: no-referrer`. The secret is generated in memory and is never stored in the application database, connector metadata, audit records, bank-facing API responses or browser storage.

The operator must immediately:

1. Copy the one-time secret into the named variable in the Fraud Shield runtime secret manager. Restart or reload the service so the gateway can read it.
2. Transfer the same secret to the bank's authorised adapter operator through the institution-approved secure credential-exchange procedure. The bank administrator cannot retrieve or view the platform-side secret through the Bank Developer Portal.
3. Refresh connector inventory and confirm that Fraud Shield detects the runtime secret.
4. Ask the bank to send a synthetic signed sandbox event. A successful event should appear as the connector's first signed event in the portal.
5. Record the change under the institution's access and change-management controls.

The bank-side connector request list reports `provisioning_status` as `pending` or `provisioned`. It never returns the HMAC secret. The platform queue shows a Provision action only for approved requests that do not yet have a registered connector.

The full secret cannot be retrieved again after provisioning. If the operator loses it before installing it in the runtime secret manager or delivering it to the bank, revoke the connector and submit a new request with a new connector ID. Do not attempt to recover the secret from logs, the database or browser history.

The existing `scripts/provision_gateway_connector.py` command remains available for controlled offline/CLI provisioning and break-glass operations. Portal provisioning and the CLI use the same connector registration rules and external secret-manager boundary.

The connector registration and gateway secret are separate from the bank's `fs_eval_` bearer API credentials. The application database stores connector metadata only; it never stores the raw HMAC secret. Key rotation remains an operator-controlled process.

## Connector lease lifecycle

Newly registered sandbox connectors receive a 90-day lease by default. Platform operations may configure `FRAUDSHIELD_GATEWAY_CONNECTOR_TTL_DAYS` or pass `--validity-days` to the provisioning command (1–365 days). The gateway enforces this expiry when looking up a connector and again inside the atomic request reservation. An expired connector cannot accept signed events until platform operations renews its lease.

The Bank Developer Portal shows each bank's connector expiry and reports an expired connector separately from a missing runtime secret or a revoked connector. The platform operations portal has a cross-bank expiry inventory and an audited renewal action. Renewal is available for active or expired connectors whose bank tenant remains active; revoked connectors cannot be renewed. Renewal does not rotate or reveal the HMAC secret. Use the separate secret-rotation procedure for key changes.

Connectors that predate the lease policy and have no expiry record remain active during rollout. They are visible to platform operations as having no expiry recorded and should be reviewed and placed on a managed lease.

## Platform-controlled HMAC rotation

Only an authenticated Fraud Shield `platform_admin` can issue or finalise a connector key rotation. A bank administrator cannot rotate the platform-side HMAC secret or retrieve a candidate. The portal shows the candidate once and returns no secret on refresh.

Issue a candidate through the platform portal:

```http
POST /api/v1/platform/gateway-connectors/{connector_id}/rotate
Authorization: Bearer <platform-admin-key>
Content-Type: application/json

{
  "overlap_minutes": 1440,
  "review_note": "Approved key rotation under change record CHG-001."
}
```

The overlap is bounded to 5–1,440 minutes (24 hours maximum). The response includes the one-time candidate, its key version, the exact `_NEXT` environment-variable name and the overlap expiry. Only the candidate's SHA-256 fingerprint and lifecycle metadata are stored. The response is marked `Cache-Control: no-store`, `Pragma: no-cache` and `Referrer-Policy: no-referrer`.

Follow this sequence exactly:

1. Copy the candidate into the named `_NEXT` runtime secret slot. Keep the current primary key unchanged.
2. Deliver the same candidate to the bank's authorised adapter operator through its approved secure key-exchange channel.
3. Have the bank switch its sandbox adapter and send a successful signed synthetic event during the overlap window. The gateway accepts only keys whose fingerprints match the recorded versions.
4. Promote the candidate by setting **both** the primary runtime variable and `_NEXT` to the candidate, then reload the gateway.
5. In the portal, select **Finalise key rotation** and confirm the bank-side signed test. Finalisation is refused unless the two runtime slots match the pending candidate fingerprint and the bank-side confirmation is explicitly supplied.
6. After finalisation succeeds, remove `_NEXT` from the runtime secret manager and reload the gateway again. The previous key version is no longer accepted.

The finalisation endpoint is:

```http
POST /api/v1/platform/gateway-connectors/{connector_id}/rotation/finalize
Authorization: Bearer <platform-admin-key>
Content-Type: application/json

{
  "bank_adapter_confirmed": true,
  "review_note": "Bank adapter passed signed sandbox test using key version 2."
}
```

The key-version inventory shows the active version, pending candidate version and overlap expiry without returning raw secrets or fingerprints. Rotation preparation and completion are recorded in the tenant audit trail with the named platform operator and review notes. Only one replacement may be pending per connector. If the overlap expires, the candidate stops authenticating; prepare a new candidate. For suspected compromise, revoke the connector rather than relying on the overlap window.

The API does not automatically edit the hosting provider's secret manager or transfer a key to a bank. Those actions remain controlled operator steps.

## Connector expiry, status and emergency revocation

The bank request history reports the effective connector state separately from the original request decision:

- `requested`, `approved_pending_provisioning` or `rejected` describe the review decision.
- `provisioned` means the connector metadata has been registered and a one-time HMAC secret was disclosed to platform operations. It does not by itself prove that the runtime secret is installed or that the bank adapter can authenticate.
- `expired` means the active connector lease has elapsed and the gateway will no longer accept signed events.
- `revoked` means platform operations has disabled the connector. It cannot be renewed or used to authenticate gateway events.

The bank view includes the original `request_status` and a boolean `provisioned` alongside the effective `status`, so the institution can distinguish a historical approval from a currently disabled connector. The platform queue can be filtered with `status=provisioned`, `status=expired` or `status=revoked`.

Only a Fraud Shield `platform_admin` can revoke a connector. The platform portal requires the operator to enter the actual revocation reason (5–1000 characters) and confirm the action; the supplied reason is sent to the API and stored in the audit record.

```http
POST /api/v1/platform/gateway-connectors/{connector_id}/revoke
Authorization: Bearer <platform-admin-key>
Content-Type: application/json

{"review_note":"Adapter HMAC secret exposure confirmed during incident review."}
```

The API rejects a missing or too-short reason without changing connector state. Revocation is immediate for gateway authentication and produces an atomic tenant-audit event containing the named operator, the operator-supplied review reason and the exact secret slots to remove. Platform operations must remove both the primary `FRAUDSHIELD_GATEWAY_SECRET_<CONNECTOR_ID>` and optional `FRAUDSHIELD_GATEWAY_SECRET_<CONNECTOR_ID>_NEXT` variables from the Fraud Shield runtime secret manager. The bank may already possess a copy, so revocation cannot erase a secret in the bank's secret store. The institution's credential-incident process must therefore also revoke or replace its local adapter credential.

If continued integration is required after loss or exposure, create a new connector request with a new connector ID and provision a new key. A revoked connector cannot be restored by lease renewal. Do not attempt to recover a previously displayed HMAC secret.

## Security and operational boundary

- Bank requests are scoped by the authenticated tenant, not by request-body tenant identifiers.
- Only tenant admins can request or view their institution's requests.
- Only platform admins can list the cross-tenant review queue, approve/reject, provision, renew or revoke connectors.
- Event types are restricted to `banking.transaction` and `banking.account_activity`.
- Unknown request fields are rejected, including attempted HMAC secret values.
- Request submission, approval, provisioning, renewal and revocation create tenant audit events. Revocation reason and secret-slot cleanup instructions are written in the same database transaction as the connector disablement.
- Request IDs and connector IDs are metadata; no raw core-banking credential is requested.
- Approval never creates a live data feed and does not establish connectivity to Temenos, FLEXCUBE, Finacle or another core-banking platform.
- The gateway remains an evaluation integration path using the existing SQLite-backed store. It is not a certified production integration, a payment-authorisation endpoint, or a 200 ms end-to-end SLA.
