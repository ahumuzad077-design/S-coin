# Explainable Investigator v1

## Purpose

The investigator layer turns a tenant-scoped alert into a reviewable case file. It assembles existing event records, versioned Banking Shield or Network Intelligence assessments, directly connected pseudonymous graph edges, mapped investigator checks, case notes and case-status history.

It does not independently verify the source data or decide that an account or person committed fraud. The investigator summary is deterministic and grounded only in records stored for the authenticated tenant. No external intelligence or LLM-generated evidence is used.

## Evidence bundle

The case endpoint returns:

- Trigger alert, event and detector assessment.
- A timeline of the trigger event and related events within a 24-hour window around graph nodes directly connected to the trigger.
- Banking or network detector assessments associated with those event records.
- Pseudonymous graph relationships without raw supplied reference tokens.
- Recommended investigator checks mapped to known finding codes.
- Analyst notes and a chronological case-status history.
- Explicit limitations and evidence-selection bounds.

Selection is capped at 200 related graph edges and 50 event records. A case with no graph links still includes its trigger event and assessment.

Timeline attributes are filtered through the event-type allowlist, and every `*_ref` field is omitted. Graph identifiers remain tenant-scoped hashed values, not customer identities.

## Case workflow

Allowed status transitions:

| Current status | Allowed next status |
|---|---|
| new | triaged, investigating |
| triaged | investigating, resolved |
| investigating | resolved |
| resolved | investigating (reopening requires a reason) |

A resolution requires a reason. Reopening a resolved case requires a reason. Every status change writes a separate status-history row and tenant audit event. Case notes are append-only through the API and each note is audited.

Analyst feedback labels remain separate from case status. Submitting feedback on a new alert moves it to triaged; submitting feedback on a case already in progress or resolved preserves its current status.

## Endpoints

All endpoints require an authenticated tenant evaluation key.

- `GET /api/v1/alerts/{alert_id}/investigation`: retrieve the case evidence bundle.
- `POST /api/v1/alerts/{alert_id}/notes`: add an analyst note (maximum 2,000 characters).
- `POST /api/v1/alerts/{alert_id}/status`: request a status transition and return the refreshed case.
- The existing `GET /api/v1/alerts/{alert_id}` and feedback endpoint remain available.

Case retrieval and mutations are tenant-scoped. A read-only evaluator may retrieve a case but cannot add notes, submit feedback or change its status.

## Evaluation console

At `/evaluation`, select an alert. The Explainable Investigator panel displays the evidence timeline, detector assessments, pseudonymous graph relationships, recommended checks, notes and status history. Analysts can add notes and move the case through the workflow. Resolution and reopening require a reason.

## Limitations before a bank pilot

- The case bundle is a deterministic evidence assembly, not an independently verified report.
- Related-event retrieval is bounded and does not traverse the full graph.
- The current storage is local SQLite, not a high-availability bank case-management database.
- Notes and audit records are not cryptographically tamper-evident.
- No bank connector, real-time payments integration, customer communication, payment blocking or account restriction is enabled.
- No external legal, privacy, security, regulatory or independent model validation is claimed.

Before using real customer data, complete institution-approved data access, privacy review, retention policy, access governance, encryption, deployment isolation, immutable audit controls, monitoring and scale testing.
