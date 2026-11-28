# 06 — Stage 5: Enterprise Evaluation Programme

## Objective

Give suitable banks, telecoms and other enterprises a safe way to evaluate the product and decide whether to sponsor a controlled pilot.

## 1. What to send a prospect

The default package should contain:

1. A short tailored introduction and a proposed 20–30 minute demonstration.
2. A secure demo URL and a named, time-limited evaluator account.
3. A one-page product overview describing only working capabilities.
4. A module-specific capability sheet.
5. A technical architecture diagram and data-flow summary.
6. A security and privacy overview, including limitations and current assurance status.
7. A short evaluation guide with tasks and feedback questions.
8. A clear statement that the demo uses synthetic data and is not connected to the prospect's production systems.

Do not automatically attach the source repository.

## 2. Repository access policy

Repository access is an optional technical-review route, not the default demo route.

Before granting access:

- complete secret scanning and remove secrets from current history; rotate any exposed credentials;
- remove customer data, test credentials, private certificates, internal hostnames and confidential infrastructure details;
- review licences and third-party dependencies;
- create a dedicated private mirror or a carefully scoped read-only access arrangement;
- grant access only to named evaluators;
- use least privilege and an agreed access-expiry date;
- avoid granting write, admin, deployment or production-environment access;
- define confidentiality, intellectual-property and permitted-use terms with legal advice;
- log access and revoke it at the agreed end date.

A repository snapshot can still reveal implementation details. A hosted sandbox is usually better for early-stage prospect evaluation.

## 3. Evaluation phases

### Phase A — Discovery

Understand the buyer's fraud/threat problem, existing systems, operating workflow, stakeholders, procurement process, data restrictions and success criteria.

### Phase B — Synthetic-data demonstration

Show relevant modules using the controlled demo environment. Ask the prospect to score usefulness, alert explanations, analyst workflow and integration relevance.

### Phase C — Technical review

Share architecture, API contract, security questionnaire responses, data-flow diagram, threat model, deployment options, data retention and current testing evidence. Do not claim certifications that are not held.

### Phase D — Controlled pilot proposal

Agree in writing:

- business owner and technical owner;
- exact pilot use case and out-of-scope items;
- tenant and environment boundary;
- data fields and lawful authority to process them;
- whether any personal data is involved;
- data controller/processor roles and contractual terms;
- permitted data residency and subprocessors;
- security requirements and incident contacts;
- evaluation period and exit plan;
- success metrics, baseline and ground truth;
- human decision authority;
- integration permissions and rate limits;
- support, fees and acceptance process.

### Phase E — Pilot review

Review measured performance, user feedback, false positives/negatives, operational impact, security findings and integration effort. Recommend expand, remediate or stop.

## 4. Pilot metrics

Agree target values with the customer before the pilot. Do not invent universal targets. Suggested measures:

- precision = true positives / all predicted positives;
- recall = true positives / all actual positives in the labelled evaluation set;
- false-positive rate = false positives / all actual negatives;
- false-negative rate = false negatives / all actual positives;
- time to detect;
- time to triage;
- analyst review time per alert;
- alert volume per 1,000 events;
- percentage of alerts with usable explanations;
- analyst override rate;
- integration reliability and processing latency.

Always show class balance, sample size, labelling method, date range, missing data, and confidence intervals where appropriate. A high accuracy score on an imbalanced dataset can be misleading.

## 5. Buyer-specific angles

- **Banks:** suspicious transaction sequences, account takeover indicators, explainable alerts and investigation workflow.
- **Telecoms:** SIM-change/OTP patterns, mobile-money indicators and customer-report triage.
- **Other enterprises:** phishing, brand impersonation, vendor payment changes and BEC indicators.

These are proposed use cases, not claims about any named organisation's internal systems or observed fraud cases.

## 6. What a pilot is not

- not permission to access all customer data;
- not permission to scan or attack third-party systems;
- not permission to change payment, account or SIM status;
- not a claim of regulatory approval;
- not a production rollout by default;
- not permission to train shared models on the customer's data.

## 7. Stage 5 exit criteria

- A repeatable demo and evaluator onboarding process exists.
- A complete, honest technical and security pack is ready.
- Repository sharing is controlled and optional.
- A standard pilot scope and data-processing checklist exists.
- Metrics and acceptance criteria are agreed before any pilot data is analysed.
- There is a documented customer approval and rollback path.