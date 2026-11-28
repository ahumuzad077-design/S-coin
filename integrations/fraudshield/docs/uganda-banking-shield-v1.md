# Uganda Banking Shield — implementation note

## Status

This branch adds the first deterministic Banking Shield module. It is a development/demo capability only. It is not a bank integration, a production fraud service, a calibrated model, or a regulatory approval.

## Scope

The module accepts two canonical event types already defined by the repository:

- `banking.transaction`
- `banking.account_activity`

It returns a versioned, explainable operational priority score, detector findings, evidence references and a human-review requirement.

## Initial signals

### Transaction activity

- High or elevated one-hour transaction velocity.
- New beneficiary, with a higher-weight signal when combined with a configured currency amount threshold.
- Shared-device reference, with an explicit reminder that shared devices may be legitimate.
- Transaction context mismatch.
- A combined signal when a new beneficiary, shared-device signal and elevated velocity occur together.

The default amount threshold is configured for UGX only. Amount thresholds are expressed in the source currency's smallest ISO 4217 unit. Other currencies are not evaluated by the amount rule until their own thresholds and source-unit handling are explicitly configured.

### Account activity

- Repeated failed logins together with a new-device signal.
- A privileged action shortly after a password reset.
- A new device together with a context mismatch.

## Safety and decision boundaries

- Every result requires human review.
- A score is an operational triage priority, not a calibrated probability of fraud.
- A finding is not proof that a customer or account is fraudulent.
- No account freeze, payment decline, payment reversal, customer message or external action is performed.
- Missing or unsupported input is disclosed as a limitation rather than silently treated as a normal value.
- Tenant identity is taken from the trusted `TenantContext`; it is not accepted from the event body.
- The module checks the event-analysis permission and rejects cross-tenant events even when invoked outside the module registry.

## Evaluation

The new unit tests use synthetic events and cover benign transactions, combined signals, account-takeover indicators, unsupported currencies, malformed values, role restrictions and tenant boundaries.

Before any bank pilot:

1. Run the full repository test suite and static/security checks.
2. Integrate the module behind the existing server-side module registry and tenant policy.
3. Add authenticated event persistence, alert lifecycle and audit controls.
4. Complete customer-specific data protection, legal, security and architecture review.
5. Obtain written approval for the data source and pilot scope.
6. Validate thresholds against properly authorised historical data and report precision, recall, false-positive and false-negative rates with sample sizes.

## Not included in this branch

- Production authentication or user management.
- Live RTGS, ACH, mobile-money, core banking or telecom connectors.
- Cross-institution data sharing.
- An externally hosted language model.
- Automated transaction intervention.
- Claims about detection accuracy, bank adoption, certification or regulatory endorsement.
