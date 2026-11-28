# Privacy-protected institutional intelligence exchange

## Purpose and scope

The intelligence-sharing API is an opt-in, evaluation-stage consortium capability. It allows approved member institutions to contribute tightly-scoped risk indicators and receive a thresholded corroboration result during an authorised investigation.

It is **not** a national fraud database, a live bank connection, a regulator-approved information-sharing scheme, or a production-grade privacy-preserving computation network. Institutions must not submit real customer data to the current evaluation deployment.

## Privacy model

The shared catalogue stores only:

- A random indicator identifier.
- Consortium and contributor tenant identifiers for governance and audit inside the platform.
- An entity category.
- A consortium- and entity-scoped HMAC-SHA-256 digest of an approved opaque reference.
- An allowlisted detector pattern code.
- A source alert reference retained inside the contributor's own record.
- Agreement version, approval metadata, expiry and revocation metadata.

The catalogue does **not** store the submitted opaque reference. Query responses disclose only allowlisted pattern codes and severity where the configured independent-member threshold is met. Responses do not disclose contributing institutions, source alert IDs, raw references, transaction amounts, customer names, phone numbers, account numbers, transaction narratives or device identifiers.

References must be high-entropy opaque tokens (16–128 permitted characters). Email addresses and other personal identifiers are rejected by the schema. Each proposal and query must also prove that the reference is represented in the authenticated institution's local, pseudonymous graph evidence for the specified alert. This prevents an unrelated alert from being used as a lookup oracle and prevents a contributor from attaching an arbitrary token to a valid finding.

### Cross-institution token consistency

Matching is only possible when participating institutions use the same consortium-approved opaque token for the same underlying entity. Independently salted, institution-local tokens will not match. The current service consumes tokens; it does not implement a private-set-intersection protocol, OPRF service, or tokenization broker.

Before any real institution is onboarded, the consortium must select and assess a trusted tokenization approach (preferably an HSM/KMS-backed privacy broker or audited OPRF/PSI design) so that raw identifiers do not pass between institutions or into this API. Institutions must never use a shared plain hash of account numbers, phone numbers, national IDs or other guessable identifiers.

The server-side `FRAUDSHIELD_INTEL_HMAC_KEY` must contain at least 32 bytes of high-entropy secret material, must be stored in a managed secrets service, and must never be committed to source control or shared with member institutions. The key is consortium matching infrastructure, not an institution credential. The current implementation has one configured key and does not yet provide managed rotation/versioned-key migration; production deployment must add that capability and a managed key service before handling real data.

## Governance workflow

1. A platform administrator creates a consortium and publishes a policy/agreement version and minimum independent-source threshold (2–5).
2. A tenant administrator explicitly requests membership by accepting that exact agreement version.
3. A platform administrator approves membership. A suspended, revoked or withdrawn member cannot contribute or query; its indicators no longer count.
4. An analyst with the appropriate tenant permission may propose an indicator only from a local alert that is already under investigation or resolved, and only when the submitted entity reference is present in the local alert's graph evidence.
5. A different authorised tenant administrator must approve the proposal. The proposer cannot approve their own indicator.
6. An active member may query only against a local triaged/investigating case, for one of the enumerated permitted purposes, and only for an entity represented in that case's graph evidence.
7. Query results include a pattern only after the configured number of distinct, active member institutions has independently contributed and approved that pattern.
8. Contributors can revoke individual indicators. Tenant administrators can withdraw membership. Indicators expire after no more than 90 days.

## API surface

All endpoints require a tenant-scoped bearer credential.

| Endpoint | Permission | Purpose |
|---|---|---|
| `POST /api/v1/intelligence/consortia` | `intelligence:admin` | Create a consortium |
| `POST /api/v1/intelligence/consortia/{id}/membership` | `intelligence:membership_request` | Request membership under the exact current agreement |
| `POST /api/v1/intelligence/consortia/{id}/membership/approve` | `intelligence:admin` | Approve a tenant request |
| `POST /api/v1/intelligence/consortia/{id}/membership/revoke` | `intelligence:admin` | Revoke membership |
| `POST /api/v1/intelligence/consortia/{id}/membership/withdraw` | `intelligence:membership_request` | Withdraw own tenant from the consortium |
| `GET /api/v1/intelligence/memberships` | `tenant:read` | List the authenticated tenant's memberships |
| `POST /api/v1/intelligence/indicators` | `intelligence:propose` | Propose an evidence-linked indicator |
| `GET /api/v1/intelligence/indicators` | `intelligence:propose` | List the authenticated tenant's proposals |
| `POST /api/v1/intelligence/indicators/{id}/approve` | `intelligence:approve` | Approve an indicator by a different actor |
| `POST /api/v1/intelligence/indicators/{id}/revoke` | `intelligence:revoke` | Revoke a contributed indicator |
| `POST /api/v1/intelligence/query` | `intelligence:query` | Retrieve thresholded corroboration for a local case |

The API rejects request fields not defined in its strict Pydantic models. Authentication context, tenant identity and role permissions come from the server-side credential record, never from request JSON.

## Audit and operational controls

- Membership requests, approvals, revocations and withdrawals are audited.
- Indicator proposals, approvals and revocations are audited.
- Queries are audited with tenant, actor, consortium, local case, entity type, purpose and whether a corroborated match was returned. The raw reference is not placed in the audit details.
- Querying institutions never receive member identities or source case references.
- The querying institution's own contribution is excluded from the independent-source count.
- Consent/agreement version changes invalidate old contributions because the active membership version must match the indicator's agreement version.
- Expiry and revocation are applied during lookup, not merely hidden in the user interface.

## Required before production or a live pilot

The current code is an evaluation foundation using the local SQLite store. Before real institutional data is processed, complete:

- Formal data-sharing agreement, purpose limitation, lawful-basis review, regulator engagement and incident/breach obligations for each participating institution.
- DPIA and threat modelling, including collusion, token guessing, membership abuse, malicious indicators, poisoning, enumeration, compromised administrator credentials and insider access.
- HSM/KMS key custody, rotation, versioning, emergency rotation and disaster recovery.
- A vetted privacy-preserving common tokenization/OPRF/PSI service. Do not rely on institutions sharing raw identifiers or a consortium-wide plain hash.
- Production database isolation, encryption at rest and in transit, backup/restore tests, retention/deletion controls, rate limiting, monitoring and independent penetration testing.
- Institutional onboarding, identity proofing, least-privilege role mapping, dual control and revocation procedures.
- A documented human-review policy. A corroborated indicator is an investigative lead, not a fraud verdict and must not automatically block a payment or restrict an account.

No bank, payment switch, Bank of Uganda or other regulator is connected or represented as having approved this evaluation implementation.
