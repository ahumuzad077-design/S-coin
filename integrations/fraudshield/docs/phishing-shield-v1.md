# Phishing Shield v1

## Scope and safety boundary

Phishing Shield v1 provides tenant-scoped, explainable analysis of URLs and RFC-style email samples. It analyses submitted content as untrusted data. The service does not browse arbitrary destinations, resolve DNS, fetch redirects, download remote resources, execute scripts or attachments, or render submitted HTML.

This is an evaluation capability. Findings are heuristics and source-provided authentication metadata, not proof that a URL, sender or email is malicious.

## Tenant-protected domains

A tenant administrator maintains its own protected-domain list:

- \`GET /api/v1/phishing/protected-domains\`
- \`POST /api/v1/phishing/protected-domains\` with \`{"domain":"bank.example"}\`
- \`DELETE /api/v1/phishing/protected-domains/{domain}\`

Only tenant administrators can change the list. Domains are validated as hostnames and IDNA-normalised. URLs, paths, credentials, ports and IP addresses are rejected. Lists are tenant-scoped; one institution's protected brands are not visible to another tenant.

Brand similarity is a transparent string heuristic over hostname labels, not a public-suffix-aware domain reputation service. Configure only the exact domains that the tenant is authorised to protect. The score is an investigative hint and can produce false positives or miss sophisticated impersonation.

## URL analysis

Submit:

\`POST /api/v1/phishing/url/analyse\`

    {
      "url": "https://paypai.example/login/verify"
    }

The service accepts absolute HTTP or HTTPS URLs up to 4,096 characters. It derives and stores only bounded features, including URL length, HTTPS use, Punycode, IP-literal and non-public IP-literal status, non-standard port, user information in the authority, subdomain depth, protected-brand similarity and credential-related path-term counts.

The response includes the observed hostname and a tenant-scoped assessment. It does not return or persist the full URL, path, query string, username or password. The system does not resolve the hostname, open a socket, fetch a redirect or request the page.

### URL finding catalogue

- \`PHISH_URL_USERINFO_TRICK\`
- \`PHISH_URL_IP_LITERAL\`
- \`PHISH_URL_NON_PUBLIC_IP\`
- \`PHISH_URL_PUNYCODE\`
- \`PHISH_URL_UNUSUAL_PORT\`
- \`PHISH_URL_NO_HTTPS\`
- \`PHISH_URL_DEEP_SUBDOMAINS\`
- \`PHISH_URL_BRAND_LOOKALIKE\`
- \`PHISH_URL_CREDENTIAL_PATH\`

## Email analysis

Submit an RFC-style \`.eml\` sample:

\`POST /api/v1/phishing/email/analyse\`

    {
      "eml_content": "From: Example <notice@example.test>\\r\\nSubject: Sample\\r\\n\\r\\nPlease review."
    }

The sample is limited to 256 KiB. The parser reads headers and bounded plain-text parts. It extracts From and Reply-To domains, supplied Authentication-Results (SPF, DKIM, DMARC), HTTP/HTTPS links from plain text, attachment count from MIME metadata, and simple urgency-language indicators.

Attachments are counted by metadata only. Attachment bytes are not extracted, stored, scanned or executed. HTML is not rendered. Embedded URLs are analysed as strings only and are never fetched. Raw message headers, subject, body, addresses, link paths, query strings and attachment contents are not stored; only derived signals and an assessment are retained.

Authentication-Results headers come from the submitted message and are not independently verified by FraudShield. A sender can include forged headers. Analysts must confirm the headers were added by the receiving mail infrastructure before treating them as reliable authentication evidence.

### Email finding catalogue

- \`PHISH_EMAIL_SPF_FAIL\`
- \`PHISH_EMAIL_DKIM_FAIL\`
- \`PHISH_EMAIL_DMARC_FAIL\`
- \`PHISH_EMAIL_REPLY_TO_MISMATCH\`
- \`PHISH_EMAIL_BRAND_IMPERSONATION\`
- \`PHISH_EMAIL_LOOKALIKE_LINK\`
- \`PHISH_EMAIL_SUSPICIOUS_LINK_STRUCTURE\`
- \`PHISH_EMAIL_MANY_LINKS\`
- \`PHISH_EMAIL_HAS_ATTACHMENTS\`
- \`PHISH_EMAIL_URGENCY_LANGUAGE\`
- \`PHISH_EMAIL_SPF_SOFTFAIL\`
- \`PHISH_EMAIL_MALFORMED_MIME\`

## Assessment access

- \`GET /api/v1/assessments/{event_id}/phishing\` — retrieve the assessment within the authenticated tenant.
- \`GET /api/v1/alerts\` and the existing investigation endpoints — review findings in the tenant's case workflow.
- \`GET /api/v1/modules\` — view the tenant's module entitlement and supported event types.

The generic event ingestion endpoint rejects \`phishing.url\` and \`phishing.email\` events. Use the dedicated analysis endpoints so the service—not the submitting client—derives the stored features.

## Privacy and handling details

- Raw URL and email content are handled in the request process only and are not inserted into the event store.
- Event rows contain a UUID, type, timestamp, source label and allowlisted derived features.
- Tenant-specific protected-domain lists are access-controlled and audited.
- Submitted text is never treated as an instruction to the system.
- The current service does not log request bodies in application code. Production reverse proxies and observability systems must also be configured not to capture request bodies or sensitive query strings.
- Email analysis runs synchronously with a bounded message size and no external network requests.

## Evaluation status and limitations

Synthetic unit and API tests cover URL parsing, scheme rejection, protected-domain matching, Punycode, IP literals, email authentication metadata, Reply-To mismatch, link parsing, attachment metadata, content non-persistence, role checks and tenant isolation.

The current implementation does not include:
- a licensed or independently verified live threat-intelligence feed;
- DNS age or domain registration lookups;
- redirect-chain analysis or page-content retrieval;
- sandboxing or antivirus scanning of attachment bytes;
- a standards-grade public-suffix list or advanced multilingual confusable-character engine;
- a production email-gateway connector or mailbox ingestion service;
- validated precision/recall, production throughput or detection-latency claims.

No URL is declared malicious solely because it has a weak signal. All detections require human review. Do not paste confidential links or messages unless the tenant has authority to submit them for this evaluation and has approved the relevant data-handling workflow.
