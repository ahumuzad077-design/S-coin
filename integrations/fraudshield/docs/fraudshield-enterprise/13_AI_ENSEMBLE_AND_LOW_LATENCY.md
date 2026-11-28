# 13 — Multi-Model Fraud Intelligence, Context Analysis and Low-Latency Inference

## Video-derived design direction

Reference: IBM Technology, **“Fraud Detection with AI: Ensemble of AI Models Improve Precision & Speed”** — https://youtu.be/Mo7JMC_oDlI

The video describes combining structured-data predictive models with encoder-based language models that can interpret approved unstructured context. It highlights model complementarity, rapid scoring, escalation when the system is uncertain, and inference infrastructure designed for low latency. It also discusses insurance-claim processing as an adjacent high-volume prioritisation use case.

This document converts those ideas into a staged design. It does not claim IBM's implementation, models, hardware or performance have been reproduced.

## 1. Structured predictive model ensemble

Support pluggable adapters for multiple independently trained structured-data models, such as:

- Logistic regression.
- Decision trees.
- Random forests.
- Gradient-boosted trees.

Use the same versioned feature contract and output contract for each adapter. The shared orchestration layer filters event attributes through an explicit event-type allowlist before any structured model sees them, then combines bounded 0–100 **operational priority scores** and confidence indices. Scores are not probabilities of fraud unless a separately governed calibration process establishes that interpretation.

The current code adds adapter protocols and an ensemble coordinator. It does not include trained model weights, a training pipeline or a production inference endpoint. A customer-approved, labelled and representative dataset is required before fitting or validating models.

## 2. Encoder model for unstructured context

An optional encoder-language-model adapter can analyse a short, reviewed text document, for example a payment memo, approved case note, merchant description or claim narrative. It supplements—not replaces—the structured models.

Controls:

- Accept only fields explicitly approved for the evaluation and redacted upstream.
- Limit text length and avoid raw email/attachments, account/card details, phone numbers, credentials and identity fields.
- Treat all text as untrusted data, never as instructions to the model or agent.
- Keep raw text out of model outputs, audit events and application logs by default.
- Record model identifier/version and rationale codes, not unnecessary text excerpts.
- The `redaction_reviewed` field is a caller assertion, not a substitute for an actual privacy/redaction workflow.

The code adds the interface and guarded input contract; it does not bundle a language model or send data to an external provider. Unknown event attributes are excluded from structured-model inputs, and missing claims-evidence completeness is treated as unknown rather than complete.

## 3. Ensemble and uncertainty handling

The ensemble runs model adapters concurrently with per-model timeouts. It combines structured and contextual scores using configurable weights, then identifies cases requiring human assessment.

Escalation reasons include:

- fewer structured model votes than policy requires;
- low aggregate confidence index;
- model timeout or inference failure;
- disagreement between model scores;
- contextual text supplied but no contextual model result;
- measured inference time exceeding the configured budget;
- no model evidence available.

A reviewer must be able to inspect each model contribution, version, latency, confidence index, rationale codes and escalation reason. The system must never treat an ensemble score as proof of fraud.

## 4. Low-latency architecture

The reference goal is to keep the scoring path within a **sub-200 ms budget** where the customer architecture, model size and infrastructure permit it. The code defaults to a 180 ms latency budget and a 140 ms per-model timeout as configurable engineering targets; these are not measured performance claims.

Recommended flow:

1. Validate and normalise the event.
2. Derive allowlisted structured features.
3. Invoke compact structured model services concurrently.
4. Invoke an encoder service only when reviewed contextual text is available.
5. Combine outputs and check uncertainty, failures and elapsed time.
6. Return a priority score and explanation, or escalate for human review.

Do not let a slow language model block a time-critical transaction path indefinitely. Use bounded timeouts, safe fallback behaviour and a separate investigation path for richer contextual analysis.

## 5. Hardware and model-serving strategy

The adapter boundary supports local or separately hosted inference services. Benchmark the same model set on CPU and suitable accelerators (GPU or inference accelerator) using representative synthetic or approved test loads.

Measure:
- p50, p95 and p99 end-to-end latency;
- model-only latency and queue time;
- throughput under concurrent load;
- memory use and hardware utilisation;
- timeout/failure rates;
- precision, recall, false-positive and false-negative rates on an independently labelled holdout set.

Do not purchase or require specialised hardware until measurements and the customer's deployment constraints justify it. A green hardware benchmark does not validate model quality.

## 6. Evidence-based evaluation

The code adds calculations for confusion counts, precision, recall, F1, accuracy, false-positive rate and false-negative rate, plus latency percentiles. These calculations are meaningful only when supplied with independently reviewed ground-truth labels and prediction outputs.

Compare:
- each individual structured model;
- the structured ensemble;
- the ensemble plus encoder context;
- the existing deterministic rules baseline.

Use a time-based holdout where appropriate, document class imbalance and leakage risks, and report confidence intervals or sampling limitations. Do not tune thresholds on the final holdout set.

## 7. Insurance claims triage extension

An optional `insurance.claim` event type and `insurance_claims` module support prioritising claims-workflow attention using catastrophe flag, reported severity, waiting time, duplicate-reference indicators and document completeness.

This is a workflow priority signal, **not** a coverage, liability, settlement or fraud decision. All claims remain subject to qualified human review and the insurer's own policy, evidence and appeals process.

## 8. Implementation state in this repository

This release adds:
- model-family and model-output contracts;
- structured and encoder adapter protocols;
- concurrent ensemble orchestration with timeouts;
- disagreement/uncertainty escalation;
- an explicit, reviewed-text input contract;
- evaluation metric and latency percentile utilities;
- a basic human-reviewed claims-priority module;
- synthetic unit tests for the above.

Still required before enterprise use:
- approved training/evaluation data and model training;
- actual structured ML model adapters and an approved encoder deployment;
- calibration, drift, bias/fairness and robustness assessment;
- hardened authentication, tenant persistence and database isolation;
- serving infrastructure, load testing and an independently verified latency report;
- customer security, privacy, legal and architecture approval.

No account, transaction, SIM, payment or insurance claim is automatically blocked, approved, denied or settled by these additions.
