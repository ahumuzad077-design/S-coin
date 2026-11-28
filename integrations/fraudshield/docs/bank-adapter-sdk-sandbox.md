# Bank Adapter SDK and Integration Sandbox v1

## Purpose and boundary

The Python SDK is a reference client for the signed Bank Integration Gateway at:

`POST /api/v1/gateway/{connector_id}/events`

It demonstrates how an institution-side adapter can construct a minimised event, sign the exact request bytes, send it over HTTPS, and retry safely. The sandbox runner sends only fabricated events. It is not a connector for a named core-banking product, a live bank integration, production credential issuance, or a payment authorisation path.

The gateway remains language-agnostic HTTP/HMAC. This first SDK is Python; Java, .NET, Go and other adapters can implement the same documented wire protocol.

## Institution credentials: tenant API keys versus connector secrets

There are two separate authentication layers. They are not interchangeable.

### Tenant API keys

The first bank `tenant_admin` credential is issued by an authorised Fraud Shield platform administrator only after the institution passes the onboarding review and enters the sandbox stage. The credential is scoped to that bank's tenant and is displayed once.

The bank's tenant administrator then signs in to the Bank Developer Portal at `/bank-portal` and can issue restricted developer credentials through `POST /api/v1/bank/credentials`. The available roles are `analyst`, `auditor` and `evaluator`; bank administrators cannot create another tenant administrator key. Credentials can be listed and revoked through the bank credential endpoints. Keys currently use the `fs_eval_` prefix, are stored as server-side hashes, and are for sandbox evaluation only. Production keys are not enabled.

### Gateway connector secret

The bank's core-banking adapter authenticates to `/api/v1/gateway/{connector_id}/events` using its own connector ID and a separate, unique HMAC-SHA256 secret. The current v1 procedure provisions the connector through the Fraud Shield operations command shown below; the secret is printed once and must be injected into the Fraud Shield runtime secret manager and the bank's approved adapter secret store. Do not reuse one bank's secret for another bank or put it in source control, frontend code or normal application logs.

The `fs_eval_` tenant bearer key is for tenant administration and tenant APIs. It is **not** the HMAC secret used by the signed gateway endpoint.

### Access to the bank's core banking system

The bank's own core-banking administrator creates and approves a least-privilege integration identity for the bank-side adapter. That identity is used inside the bank's controlled environment to read only the agreed event source. Its password, private key or database credential is not sent to Fraud Shield. The adapter maps approved events to opaque references, signs the minimised payload using the connector secret and sends it to the Fraud Shield gateway. No direct Fraud Shield database login to the bank's core system is created by this SDK.

This workflow is sandbox-only. A live connection requires a bank-specific adapter, the bank's security review, an approved connectivity pattern, TLS/mTLS and production-grade secret/key management.

## What's included

- `fraudshield_sdk.GatewayClient`: synchronous HTTP client for signed gateway requests.
- Strict client-side checks for the event envelope, banking event types, attribute allowlists, scalar values, token-style references and the 32 KiB body limit.
- Compact deterministic JSON serialization; the exact same bytes are signed and transmitted.
- HMAC-SHA256 v1 over HTTP method, exact request path, timestamp, nonce and raw body.
- New nonce and timestamp for every attempt.
- Bounded retries for transient transport/HTTP failures while preserving the event ID and exact body for server-side idempotency.
- Separate server processing time and client round-trip telemetry.
- Five synthetic cases: benign transfer, new beneficiary/high value, elevated velocity, shared device/context mismatch and an account-takeover pattern.
- A fictional mapper example for records already tokenised by a bank.

## Run the local dry-run sandbox

Install the SDK from the repository root (or install the built wheel in your bank adapter project):

```bash
python -m pip install -e .
```

Then run the dry-run from any working directory:

```bash
fraudshield-gateway-sandbox --dry-run
```

The dry run prints the event envelopes and sends no HTTP requests.

## Connect the sandbox to a local evaluation gateway

First create or use an evaluation tenant and a tenant administrator. The platform/bank onboarding workflow can provision a tenant, or the local evaluation tools can create one. Register a connector against the same database used by the app:

```bash
python scripts/provision_gateway_connector.py \
  --tenant-id demo-bank-alpha \
  --connector-id demo-bank-alpha-core \
  --source-system corebanking.adapter1 \
  --actor-id local-platform-operator
```

The command prints the connector secret once. It does not upload it to the host. Store it in the local runtime environment (never commit it):

**macOS/Linux**

```bash
export FRAUDSHIELD_GATEWAY_SECRET_DEMO_BANK_ALPHA_CORE='<one-time-secret-from-provisioning>'
export FRAUDSHIELD_GATEWAY_URL='http://127.0.0.1:8000'
export FRAUDSHIELD_GATEWAY_CONNECTOR_ID='demo-bank-alpha-core'
export FRAUDSHIELD_GATEWAY_SECRET="$FRAUDSHIELD_GATEWAY_SECRET_DEMO_BANK_ALPHA_CORE"
python -m uvicorn app.main:app --reload
```

**Windows PowerShell**

```powershell
$env:FRAUDSHIELD_GATEWAY_SECRET_DEMO_BANK_ALPHA_CORE = '<one-time-secret-from-provisioning>'
$env:FRAUDSHIELD_GATEWAY_URL = 'http://127.0.0.1:8000'
$env:FRAUDSHIELD_GATEWAY_CONNECTOR_ID = 'demo-bank-alpha-core'
$env:FRAUDSHIELD_GATEWAY_SECRET = $env:FRAUDSHIELD_GATEWAY_SECRET_DEMO_BANK_ALPHA_CORE
python -m uvicorn app.main:app --reload
```

Open a second terminal using the same environment variables and run:

```bash
fraudshield-gateway-sandbox
```

The runner reports the gateway status, server-side handler processing time and client round-trip time. The SDK uses HTTPS for non-local hosts and permits plain HTTP only for localhost development.

For a bank-approved runtime, configure the connector-specific variable named by the provisioning utility in the authorised secret manager. The separate `FRAUDSHIELD_GATEWAY_SECRET` variable is only the sandbox runner's local input; do not reuse it across institutions.

## Use the SDK in an adapter

```python
from fraudshield_sdk import GatewayClient

event = {
    "event_id": "6d401f39-40b4-4a5c-a34a-dc04a1ab7eaa",
    "event_type": "banking.transaction",
    "occurred_at": "2026-11-08T08:00:00Z",
    "subject_ref": "bank-token-customer-001",
    "attributes": {
        "amount_minor": 250000,
        "currency": "UGX",
        "new_beneficiary": True,
        "velocity_1h": 1,
        "source_account_ref": "bank-token-account-001",
        "beneficiary_ref": "bank-token-beneficiary-001",
    },
}

import os

with GatewayClient(
    base_url="https://fraudshield.example.org",
    connector_id="bank-alpha-core",
    secret=os.environ["FRAUDSHIELD_GATEWAY_SECRET"],
) as client:
    result = client.submit_event(event)
    print(result.status, result.processing_ms, result.round_trip_ms)
```

The event identifier must remain the same when retrying the same business event. The SDK automatically reuses the event ID and identical body while generating a fresh nonce and timestamp per attempt. Do not generate a new event ID for a retry.

The example mapper at `examples/demo_core_banking_adapter.py` accepts only already-tokenised demo records. A real bank adapter must tokenise internal identifiers under the bank's approved process before building this payload. Do not send account numbers, card numbers, names, telephone numbers, national IDs, PINs, OTPs, passwords, raw customer profiles, raw database extracts or other direct identifiers.

## Error handling

- `GatewayHTTPError`: the gateway rejected the request; inspect `status_code` and optional `error_code`. The SDK intentionally does not echo request bodies or secrets in exceptions.
- `GatewayTransportError`: the request could not be completed after bounded retries. A retry of the same business event is safe when it keeps the same event ID and payload.
- `GatewayProtocolError`: the response did not match the accepted gateway contract.
- `ValueError`: local event or configuration validation failed before transmission.

The SDK supports both `GatewayClient.submit_event(event)` and `GatewayClient.submit_batch(events)`. Batch submission accepts 1–25 events, signs the exact `{"events":[...]}` request body, and validates the per-event response ordering and statuses. Automatic retries preserve the exact event body and IDs while generating a fresh nonce and timestamp. The SDK retries transport errors and HTTP 408, 425, 500, 502, 503 and 504. It does not automatically retry HTTP 429: inspect the returned `GatewayHTTPError`, wait for `Retry-After`, and call the appropriate submit method again with the same event IDs and payloads. Authentication, schema, replay and idempotency conflicts are returned immediately for operator handling. Every automatic retry is signed with a new nonce; reusing a nonce is not supported.

## Gateway rate limits

The evaluation gateway defaults to 600 authenticated requests per bank tenant per fixed UTC minute and 100,000 per bank tenant per UTC day. All connectors registered to the same tenant share those limits. Runtime operators can override them with `FRAUDSHIELD_GATEWAY_REQUESTS_PER_MINUTE` and `FRAUDSHIELD_GATEWAY_DAILY_QUOTA`. A rate-limit response is HTTP 429 with `Retry-After`; the SDK returns it to the calling adapter without an automatic retry so daily quotas are not retried prematurely. See [Bank Integration Gateway v1](bank-integration-gateway-v1.md) for the enforcement and multi-instance limitations.

## Tests

```bash
python -m pytest -q tests/test_bank_adapter_sdk.py tests/test_integration_gateway.py
python -m compileall -q fraudshield_sdk examples
```

## Synthetic concurrency and latency benchmark

The benchmark uses the signed SDK and only fabricated, run-scoped opaque references. It reports request throughput, client round-trip p50/p95/p99, server-side processing p50/p95/p99 and error rates. When a bank administrator key is supplied, it also records aggregate outbox counts and oldest pending age.

Install the project and inspect the safe default first:

```bash
python -m pip install -e .
fraudshield-gateway-benchmark --dry-run
```

To send a controlled test load to a local or institution-approved **sandbox** gateway, configure the gateway URL, connector ID and secret environment variables described above. Then explicitly confirm the synthetic writes:

```bash
fraudshield-gateway-benchmark --requests 250 --batch-size 10 --concurrency 8 --requests-per-second 5 --fail-if-p95-exceeds-target --confirm-synthetic-write
```

The benchmark defaults to 10 events per signed batch; set `--batch-size 1` to measure the single-event route, or use 1–25 for batch mode. The launch rate defaults to 5 batch requests/second and can be adjusted from 0.1 to 100 with `--requests-per-second`. A batch consumes one gateway request quota unit (not one unit per event); all connectors for that tenant share the same bank-wide allowance. The benchmark reports both batches/second and events/second, plus client round-trip and server-processing p50/p95/p99. Set `FRAUDSHIELD_BENCHMARK_ADMIN_API_KEY` to a tenant-administrator sandbox key for the same bank tenant to collect queue metrics. Add `--queue-drain-timeout-seconds 30` to observe whether pending/processing work clears within the selected window. Retries default to zero so the first-attempt request path is measured; HTTP 429 quota rejections are surfaced and counted, not retried automatically.

Queue telemetry is read through `GET /api/v1/bank/network/outbox?limit=1`. The benchmark report keeps only aggregate counts, total jobs and oldest pending age; it does not include event IDs in the report.

**Never run a synthetic load against production or real bank traffic.** Start with low concurrency on a local/sandbox instance and increase only within the institution's approved test window and quota. The application-side processing target is 186 ms; 200 ms remains the outer service-processing objective, not an end-to-end bank network SLA. The report records actual observed percentiles rather than asserting that the target was met.

## Production integration gates

Before any real bank traffic is sent:

1. Agree the bank-specific event mapping, controller/processor responsibilities, purpose, lawful basis, retention and incident workflow.
2. Use an institution-approved adapter and tokenisation service; never send raw bank identifiers.
3. Require HTTPS and preferably mutual TLS plus approved network allowlisting at the institution-facing edge.
4. Keep one secret per connector in a managed secret store/KMS; define rotation, revocation and emergency response.
5. Use a managed, highly available datastore/queue, rate limits, quotas, monitoring and tamper-evident audit controls.
6. Complete bank security assessment, privacy review, penetration testing, threat modelling and independent detector validation.
7. Load-test the full bank-to-gateway path and agree latency percentiles. The gateway's 200 ms field is a server-side engineering target, not an end-to-end guarantee or a payment decision SLA.

The sandbox has synthetic data only. It must not be used with a live bank connector until institution-specific approval and all production gates are completed.
