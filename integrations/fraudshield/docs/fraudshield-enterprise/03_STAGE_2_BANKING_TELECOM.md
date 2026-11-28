# 03 — Stage 2: Banking Shield and Telecom Shield

## Objective

Build two specialised modules on the shared core. Start with synthetic events and approved sample data. The modules should produce explainable alerts for human review.

## Banking Shield — detector catalogue

1. **Velocity anomalies:** unusually frequent transfers or attempts over a configurable time window.
2. **Amount anomalies:** amount materially outside the account or customer profile baseline, where a lawful and approved baseline exists.
3. **Beneficiary change signals:** new beneficiary followed by high-value or unusual transfer activity.
4. **Account-takeover indicators:** new device/session plus unusual activity, repeated failed authentication followed by success, or abnormal session context.
5. **Geographic/device inconsistency:** impossible-travel-like or unusual device changes only where reliable, permitted device/location signals exist.
6. **Repeated failed attempts:** bursts of failed transfers, login attempts or verification attempts.
7. **Unusual activity sequence:** event combinations that differ from a documented baseline.

Do not label a customer as fraudulent based on one weak signal. Use combinations, context, thresholds and explicit uncertainty.

## Telecom Shield — detector catalogue

1. **SIM-swap risk indicators:** a permitted SIM replacement event followed by account recovery, OTP or financial activity within a defined window.
2. **OTP abuse indicators:** unusually high OTP request volume, repeated failures, or unusual request sequences.
3. **Mobile-money activity anomalies:** high velocity, abnormal transfer sequences, unusual counterparties or threshold breaches where the client provides permitted event data.
4. **Top-up anomalies:** unusual frequency, amount or destination patterns.
5. **Account takeover indicators:** changes in device, SIM or recovery channels followed by sensitive account actions.
6. **Social-engineering reports:** customer or agent reports mapped to a controlled event taxonomy.

A SIM replacement alone is not proof of fraud. Avoid using sensitive attributes or weak demographic proxies as risk signals.

## Common detection result

Each module should produce a structured result:

```json
{
  "module": "banking",
  "risk_score": 72,
  "score_type": "priority_score_not_probability",
  "severity": "high",
  "findings": [
    {
      "rule_id": "BANK-VELOCITY-001",
      "rule_version": "1.0.0",
      "reason": "Transfer frequency exceeded the configured synthetic test threshold",
      "evidence_refs": ["evt_demo_104"]
    }
  ],
  "needs_human_review": true,
  "limitations": ["Synthetic fixture; not a validated customer baseline"]
}
```

This is an example contract, not measured performance or a claim that the detector is already implemented.

## Data and model strategy

- Use synthetic events that are clearly marked as synthetic.
- Build deterministic rule baselines first.
- Do not train on fabricated labels and present the results as real-world accuracy.
- When a customer later provides lawful, approved, de-identified or otherwise appropriately governed historical data, assess its quality and representativeness before modelling.
- Split evaluation data by time and/or entity to reduce leakage.
- Keep a holdout set that is not used for threshold tuning.
- Monitor drift and performance after deployment.
- Record false positives and false negatives with analyst review.

## Initial demo scenarios

### Banking

- unusual transfer frequency;
- newly added beneficiary plus unusual transfer;
- several failed login attempts then a successful session;
- baseline-like transaction that should not alert;
- false-positive review and analyst correction.

### Telecom

- SIM replacement followed by suspicious recovery sequence;
- repeated OTP request pattern;
- unusual mobile-money transfer burst;
- benign SIM replacement with no suspicious follow-on event;
- customer-support report linked to an investigation case.

## Stage 2 exit criteria

- Both modules register with the shared module interface.
- Each detector has unit tests, boundary tests and benign counterexamples.
- Alerts show contributing signals and evidence references.
- A reviewer can mark an alert true positive, false positive or inconclusive.
- Rules can be tuned per tenant without editing shared source code.
- No autonomous account freeze, payment block, SIM suspension or customer contact exists.
- Metrics are computed from labelled test cases and clearly labelled as test-set results.