# S Coin ecosystem deployment

This repository is the single source tree for the S Coin ecosystem.

## Product layout

- S Coin chain and client: root Go/Cosmos SDK modules and the client directory.
- Sentinel AI: integrations/sentinel/.
- MERIDIAN issuer and exchange operations: issuer/ and exchange/.
- FraudShield AI: integrations/fraudshield/.
- Ecosystem landing page and deployment contract: platform/portal/ and root compose.yaml.

The services remain separate processes and containers. They share a repository and private Compose network, not credentials, databases or regulatory authority.

## Deploy on Hangar Cloud (not Railway)

1. Connect the GitHub repository ahumuzad077-design/S-coin to Hangar.
2. Create a Docker Compose stack from this repository and select compose.yaml at the repository root.
3. Set SENTINEL_API_TOKEN as a secret variable (at least 32 characters). Set broker and model-provider credentials only if the paper-trading features require them. Never commit populated .env files or secrets.
4. Deploy the stack. Attach the primary public domain to the portal service on port 8080.
5. Attach separate HTTPS domains to scoin-web (port 80), sentinel (port 5000) and fraudshield (port 3000). Put those URLs into SCOIN_PUBLIC_URL, SENTINEL_PUBLIC_URL and FRAUDSHIELD_PUBLIC_URL, then redeploy so the portal can link to them.
6. MERIDIAN is an opt-in Compose profile. Do not enable it until a legally incorporated operator, a TLS-verified PostgreSQL connection, a trusted OIDC provider, operator TLS certificate/key files and least-privilege database roles have been configured. Its source does not enable securities trading.
7. Set SCOIN_REST_URL only to a trusted, reachable S Coin REST endpoint. The included Cosmos chain remains a development/testnet scaffold; this Compose stack does not launch a public validator network.

Hangar can deploy a Compose stack from a connected Git repository and attach a separate domain to each service. A Git push triggers a new deployment when repository integration and deploy-on-push are enabled.

## Operational boundaries

- Sentinel runs in paper mode and does not auto-start its trading worker.
- FraudShield public mode exposes public economic-intelligence pages and evaluation APIs; it does not claim a live bank feed.
- MERIDIAN is issuer-operations software, not an authorised securities exchange, broker, custodian, clearing house or settlement system.
- The S Coin chain has no approved production monetary policy, reserve/redemption setup or independently audited public network.

Run product-specific tests from each module's existing README before enabling production workloads.
