# Security model and limitations

## Demo boundary
This repository is a proof-of-concept demonstration. It seeds fictional transaction data and uses deterministic illustrative rules. It is not validated for production fraud detection and must not be connected to real banking systems without a formal security, privacy, legal, model-risk, and operational review.

## Included baseline controls
- Input validation and bounded numeric values for the scoring endpoint.
- Parameterised SQLite queries.
- HTML output escaping in the browser interface.
- Basic browser security headers, including CSP, X-Frame-Options, and nosniff.
- Audit events for seed creation and case review.
- Container runs as a non-root user.
- No secrets or external API keys required by the demo.

## Important gaps before production
- Authentication and role-based authorisation are not implemented. Do not expose this demo to the public internet or use it with sensitive data.
- The demo audit log is not tamper-proof and has no retention or signing controls.
- SQLite is for local demonstration only; use managed PostgreSQL with encrypted storage, backups, migrations, least-privilege credentials, and tenant isolation for production.
- Configure TLS, identity provider integration, MFA, rate limiting, CSRF protections for cookie-based sessions, secret management, monitoring, incident response, and dependency scanning before deployment.
- Establish a lawful data-sharing agreement, data minimisation, retention schedule, data lineage, and approval for each data source.
- Independently validate rules/models, false-positive burden, recall, precision, drift, fairness and investigator outcomes on appropriately authorised, representative data.
- Use synthetic identifiers in demos. Never include credentials, account numbers, real customer records, bank logs, or personal data in Git history.

## Decision policy
Risk scores are triage signals only. They do not prove fraud, identify a guilty person, or automatically block or reverse transactions. A qualified, authorised human reviewer must assess context and evidence before action.

## Reporting
Do not submit sensitive production data in public issues. Report suspected vulnerabilities through a private channel controlled by the repository owner.
