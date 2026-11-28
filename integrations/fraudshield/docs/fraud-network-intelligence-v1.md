# Fraud Network Intelligence v1

## Purpose

Fraud Network Intelligence adds a tenant-isolated relationship graph to the FraudShield evaluation pipeline. It complements transaction-level Banking Shield rules by identifying patterns that only become visible across several events.

It is an investigative aid. A graph pattern does not establish that a customer or account holder committed fraud. Shared devices, beneficiaries, agents and rapid payments can all be legitimate.

## Supported graph relationships

For approved banking and mobile-money event types, the ingestion service can derive:

- `TRANSFER_TO`: pseudonymous source account/wallet to destination account/wallet/beneficiary.
- `USED_DEVICE`: source account/wallet to device.
- `USED_SESSION`: source account/wallet to session.
- `VIA_AGENT`: source account/wallet to agent.
- `PAID_MERCHANT`: source account to merchant.

The source identity is taken from the approved opaque `source_account_ref` or `wallet_sender_ref` where provided, otherwise the event's already-opaque `subject_ref`. No identity is guessed when a destination or device reference is absent.

## Graph privacy boundary

Each graph node ID is derived from tenant ID, entity type and the supplied opaque reference using SHA-256. The raw reference token is not stored in `enterprise_graph_nodes` or `enterprise_graph_edges`, and graph endpoints only return the resulting pseudonymous IDs.

The evaluation event record retains the minimised input payload, including the supplied opaque references, so an authorised tenant can inspect its own accepted event. This is not a bank-grade pseudonymisation, key-management or retention design. Before a real pilot, the institution and privacy/legal teams must approve the tokenisation and linkage scheme, cryptographic approach, data retention and deployment boundary.

Reference values are validated against a token-style allowlist. Do not send account numbers, phone numbers, email addresses, names, national IDs, card numbers, passwords, PINs or OTPs.

## Detection patterns

| Pattern | Initial rule | What it means |
|---|---|---|
| Beneficiary fan-in | At least 3 distinct source accounts pay one beneficiary within 24 hours | A shared collection destination may merit review |
| Account fan-out | One source account pays at least 3 distinct destinations within one hour | Rapid distribution may merit review |
| Shared-device cluster | One device reference is linked to at least 3 accounts within 30 days | May be an agent, household or shared business device |
| Rapid pass-through | An account receives funds and sends funds onward within 30 minutes | A pass-through pattern may merit review |

Thresholds are initial heuristics for controlled evaluation, not statistically calibrated fraud rules. They must be tuned and validated with a participating institution's authorised historical data and investigator feedback.

## API

All endpoints require a tenant-scoped evaluation bearer key with the appropriate permission.

- `GET /api/v1/network/overview`: node, relationship and pattern summary.
- `GET /api/v1/network/relationships`: paginated pseudonymous graph edges; supports the approved relationship-type filter.
- `GET /api/v1/network/entities/{node_id}`: one tenant-visible node and up to 250 adjacent relationships.
- `GET /api/v1/assessments/{event_id}/network`: network assessment for an event.
- `GET /api/v1/alerts`: network alerts appear alongside Banking Shield alerts and are identified by module key `network`.

The graph queries are tenant-scoped. Missing entities and entities belonging to another tenant both return 404.

## Evaluation console

Open `/evaluation`, connect an evaluation tenant, then select one of the graph scenarios:

1. Three accounts sending to one beneficiary.
2. Three accounts associated with one device.
3. Funds received and sent onward shortly afterwards.

The console submits multiple fabricated events, refreshes the graph overview, and displays only pseudonymous node prefixes and relationship types. All findings require human review.

## Known limitations

- The graph uses SQLite and is not designed for high availability or high-throughput production graph workloads.
- The query is capped to the most recent 10,000 edges in a 30-day window for evaluation.
- No real bank, RTGS, ACH, mobile-money or cross-institution data connection exists.
- No cross-tenant graph traversal or national intelligence exchange is enabled.
- No calibrated graph model, external security assessment, penetration test, regulatory approval or bank procurement approval is claimed.
- Graph thresholds require independent validation for each institution and use case.

Before any live bank pilot, complete bank-approved integration, data protection review, a tenant-specific security architecture, deployment isolation, key/retention controls, scale testing, threat modelling and independent validation.
