# 05 — Stage 4: Enterprise Demonstration Environment

## Objective

Create a polished, repeatable demonstration that proves the product's real capabilities without exposing live customer information or connecting to production systems.

## 1. Demo environment design

Provide an isolated demo tenant with synthetic organisations, synthetic users, synthetic account references, synthetic transactions, synthetic phone references, mock domains and generated email samples. Every screen and export must visibly identify demo data.

Use separate demo tenant instances or strictly isolated sessions for each prospective organisation. Do not share one demo login or one customer's demo findings with another prospect.

## 2. Demo dashboard

Recommended views:

- overview: events analysed, alerts by severity, open cases, recent activity;
- module view: Banking, Telecom, Phishing and Enterprise;
- alert queue: filter by date, severity, module, status and rule;
- alert detail: reason, evidence, detector version, timeline and limitations;
- investigation: assignment, notes, status, feedback and closure reason;
- analytics: precision, recall, false-positive rate, false-negative rate and latency for the labelled demo fixture set;
- administration: demo users, allowed modules and expiry.

Do not use fabricated counts or performance figures. Seed the dashboard from deterministic fixture data and label it as a demonstration dataset.

## 3. Demonstration scenarios

Build a guided script with buttons that load pre-defined synthetic scenarios:

1. Banking: beneficiary change followed by unusual transfer sequence.
2. Telecom: simulated SIM-change event followed by suspicious OTP and account activity.
3. Phishing: suspicious lookalike domain and a sample phishing email.
4. Enterprise: vendor payment-detail change request with a sender mismatch.
5. Benign case: a legitimate event that should not be escalated.
6. Analyst review: mark an alert false positive and show how feedback appears in reporting.

Each scenario should show the input event, detection result, evidence, explanation, analyst decision and audit entry.

## 4. Demo safeguards

- No live customer data.
- No real payment, SMS, SIM, account or telecom control endpoints.
- No production API keys.
- No public unauthenticated admin route.
- Short-lived demo credentials and automatic expiry.
- Rate limits and resource limits.
- Reset demo data between prospects.
- Watermark demo reports.
- Prevent search or export across demo tenants.
- Make sample URLs non-clickable or clearly inert.
- Keep outbound email/SMS disabled unless using a dedicated sandbox provider.

## 5. Buyer-specific demonstration

Create a demo profile per prospect with only the modules relevant to that organisation. For example:

- Bank: Banking Shield + Phishing Shield + case investigation.
- Telecom: Telecom Shield + Phishing Shield + Enterprise Shield where relevant.
- Insurance or retailer: Phishing Shield + Enterprise Shield.

Use the prospect's actual publicly documented risks only after validating them. Do not assert that a named company has suffered a specific incident unless reliable evidence supports it.

## 6. Demo acceptance criteria

- Demo can be reset and replayed reliably.
- Every scenario has a known expected outcome.
- The interface never presents synthetic events as real customer incidents.
- All metrics are reproducible from the labelled fixture set.
- A prospect can explore only their assigned demo tenant.
- Demo environment is isolated from development and production secrets.
- The guided demonstration takes 10–15 minutes and can be completed without engineering intervention.