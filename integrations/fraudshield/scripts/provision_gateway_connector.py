from __future__ import annotations

import argparse
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.tenant_store import TenantDataStore  # noqa: E402
from app.gateway import (  # noqa: E402
    ALLOWED_BANK_EVENT_TYPES,
    gateway_secret_fingerprint,
    register_connector,
    secret_environment_name,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Register an evaluation Bank Integration Gateway connector."
    )
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--connector-id", required=True)
    parser.add_argument("--source-system", required=True)
    parser.add_argument("--actor-id", required=True, help="Named operator provisioning the connector")
    parser.add_argument(
        "--validity-days",
        type=int,
        default=None,
        help="Sandbox connector validity in days (1–365; defaults to FRAUDSHIELD_GATEWAY_CONNECTOR_TTL_DAYS or 90)",
    )
    parser.add_argument(
        "--allowed-event-types",
        default=",".join(sorted(ALLOWED_BANK_EVENT_TYPES)),
        help="Comma-separated approved banking event types",
    )
    return parser.parse_args()


def main() -> None:
    args = parse_args()
    allowed = tuple(part.strip() for part in args.allowed_event_types.split(",") if part.strip())
    store = TenantDataStore()
    store.initialize()
    secret = secrets.token_urlsafe(48)
    record = register_connector(
        store,
        connector_id=args.connector_id,
        tenant_id=args.tenant_id,
        source_system=args.source_system,
        provisioned_by=args.actor_id,
        allowed_event_types=allowed,
        validity_days=args.validity_days,
        secret_fingerprint=gateway_secret_fingerprint(secret),
    )
    env_name = secret_environment_name(args.connector_id)

    print("Bank gateway connector registered.")
    print(f"Connector ID: {record['connector_id']}")
    print(f"Tenant ID: {record['tenant_id']}")
    print(f"Source system: {record['source_system']}")
    print(f"Allowed event types: {', '.join(record['allowed_event_types'])}")
    print(f"Secret environment variable: {env_name}")
    print(f"Connector expires at: {record['expires_at']}")
    print(f"Validity days: {record['validity_days']}")
    print("ONE-TIME SECRET (copy directly to your deployment secret manager; do not commit it):")
    print(secret)
    print(f"Active HMAC key version: {record['active_secret_version']}")
    print("The application database stores only the secret fingerprint and lifecycle metadata, never this secret.")
    print("Restart/reload the service after injecting the secret into its runtime environment.")
    print("Deliver the one-time value to the bank adapter owner only through the institution-approved secure key-exchange channel.")


if __name__ == "__main__":
    main()
