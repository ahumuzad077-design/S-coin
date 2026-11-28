# 04 — Stage 3: Phishing Shield and Enterprise Shield

## Objective

Extend FraudShield to threats shared by banks, telecoms and other organisations. Treat all submitted URLs, email text, attachments and external content as hostile input.

## Phishing Shield — capabilities

### A. URL analysis

- parse and normalise URLs without silently changing their meaning;
- identify suspicious URL structure, misleading subdomains, IP-literal hosts, unusual ports and deceptive character patterns;
- compare domains with a tenant-approved list of official domains using a transparent similarity method;
- flag lookalike domains and Unicode/confusable-character patterns;
- identify known bad indicators only when connected to a legitimate, licensed or otherwise authorised threat-intelligence source;
- provide a reason for each finding and clearly distinguish heuristic suspicion from confirmed reputation data.

**Safe-fetch requirement:** The initial release should analyse the URL string and available reputation metadata without automatically browsing arbitrary URLs. If remote fetching is later added, it must run in a hardened isolated service with strict egress controls, DNS/IP revalidation, redirect limits, private/link-local/reserved IP blocking, response-size limits, timeouts, no access to cloud metadata or internal services, and no execution of downloaded content. Re-check every redirect target. Do not make the user's browser fetch the URL automatically.

### B. Email analysis

- accept a pasted or uploaded `.eml` sample only in a controlled environment;
- parse headers safely;
- inspect sender/display-name mismatch, reply-to mismatch, authentication results if present, suspicious links and urgency/payment language;
- distinguish missing SPF/DKIM/DMARC evidence from a failed authentication result;
- extract indicators without rendering active HTML;
- do not execute attachments or embedded scripts.

### C. Brand impersonation

- tenant-configured protected brand names and domains;
- domain similarity and sender-name mismatch checks;
- evidence and confidence explanation;
- analyst feedback to reduce repeated false positives.

## Enterprise Shield — capabilities

1. Business email compromise (BEC) indicators.
2. Invoice and payment-detail change anomalies.
3. Vendor impersonation and newly introduced payee risk signals.
4. Employee-reported suspicious emails or messages.
5. Unusual approval-chain or payment-request patterns where permitted business events are supplied.

The product should flag and route the activity for review; it must not independently change payment details or approve/reject invoices.

## Example event types

- `phishing.url_submitted`
- `phishing.email_submitted`
- `phishing.domain_observed`
- `enterprise.vendor_change_requested`
- `enterprise.payment_instruction_changed`
- `enterprise.employee_reported_threat`

## UI requirements

- URL analysis form with a clear warning not to submit confidential URLs unless the tenant permits it.
- Email analysis upload/paste flow with file-type and size restrictions.
- Findings separated into observed evidence, heuristic signals and external reputation results.
- Copyable indicators and exportable report.
- Safe rendering of all input; never render submitted HTML as active content.

## Stage 3 exit criteria

- URL and email parsers pass malformed-input and adversarial-string tests.
- No arbitrary URL fetch occurs in the initial demo path.
- Uploaded email content is stored only when necessary and under a defined retention policy.
- No attachment execution or active HTML rendering occurs.
- Brand comparison lists are tenant-scoped.
- Findings clearly distinguish heuristic inference from externally verified threat intelligence.
- All findings have a reason, evidence reference and review path.