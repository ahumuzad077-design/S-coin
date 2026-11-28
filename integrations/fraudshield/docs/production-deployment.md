# Production deployment and release verification

## Current repository state

FraudShield AI runs as a FastAPI application packaged in the existing `Dockerfile` and `docker-compose.yml`. The application listens on the container's `PORT` (default `3000`) and persists SQLite state under `/data/fraudstop.db`. The repository's GitHub Actions workflows are the only deployment-related automation currently present.

A read-only GitHub audit on 2026-11-08 found no configured GitHub Environment, deployment record, repository webhook, hosting-provider configuration, live URL, or provider-specific deployment credential in the repository. No hosting provider has been changed or introduced. A deploy target must be identified by the repository owner before an automatic production deploy can be safely wired.

## Implemented release safeguards

- Every `/api/health` response includes `release_sha`.
- Every HTTP response includes `X-FraudShield-Release`.
- Release identity is read from `FRAUDSHIELD_RELEASE_SHA`, `GITHUB_SHA`, or `COMMIT_SHA`, with `local` as the explicit development fallback.
- Container builds accept `BUILD_SHA` and store it in the OCI revision label and runtime environment.
- The `CI` workflow cancels stale runs for the same ref, tags the container smoke-test image with `${{ github.sha }}`, and fails if the running container does not report that exact SHA.
- Existing Python tests, frontend syntax checks, Docker Compose validation, and container persistence checks remain part of CI.
- The `Release artifact` workflow is triggered automatically by a successful `CI` workflow for every `main` push, builds an immutable SHA-tagged Docker image for the exact successful commit, saves it as a compressed image archive, and uploads it with a 90-day release audit record containing the commit SHA, ref, timestamp, and archive name. It does not depend on a registry permission or introduce a new hosting provider.
- A production deploy job is present but explicitly gated by the repository variable `FRAUDSHIELD_DEPLOY_ENABLED=true`; it cannot run accidentally without the existing host's SSH contract and production environment.

## Safe deploy contract for the existing host

Once the current host and its authenticated deploy command are supplied, configure the `production` environment with these values and the production job will follow this order:

- Variable: `FRAUDSHIELD_DEPLOY_ENABLED=true`
- Secrets: `FRAUDSHIELD_DEPLOY_HOST`, `FRAUDSHIELD_DEPLOY_USER`, `FRAUDSHIELD_DEPLOY_SSH_KEY`, `FRAUDSHIELD_DEPLOY_KNOWN_HOSTS`, and `FRAUDSHIELD_LIVE_URL`
- Existing host command: `/opt/fraudshield/deploy-blue-green.sh`, which must import the `IMAGE_ARCHIVE` value, stage an inactive release, health-check it, atomically switch traffic, and retain the prior release for rollback.

The workflow then follows this order:

1. Run the existing test, compile, frontend syntax, migration, and container checks.
2. Build the image with `--build-arg BUILD_SHA=${GITHUB_SHA}` and tag it with the full commit SHA.
3. Start the candidate release in the host's inactive slot using the existing persistent data volume and secret manager.
4. Poll `/api/health` and require HTTP 200 plus `release_sha == $GITHUB_SHA`.
5. Run the host's smoke checks against the candidate before switching traffic.
6. Promote the candidate atomically only after health and smoke checks pass.
7. Record the successful SHA in the host's existing release/audit mechanism.
8. If any check fails, leave the active release unchanged and retain the previous healthy SHA for rollback.

Do not place credentials, database URLs, HMAC secrets, or deploy tokens in Git. They belong in the current host's secret manager or GitHub Actions secrets after the host is identified.

## Remaining limitation

Automatic deployment to production and live-site SHA verification are not claimed yet because no existing hosting target, live URL, production environment, or deployment secrets are discoverable from the repository or GitHub metadata. The new workflow safely publishes an immutable release artifact, but its host deployment job remains disabled until the existing host owner provides the target and configures the exact values listed above. No replacement hosting platform has been introduced.
