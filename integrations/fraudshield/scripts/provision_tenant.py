from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.tenant_store import TenantDataStore  # noqa: E402
from app.core.tenancy import Role  # noqa: E402


def parse_expiry(value: str | None) -> str | None:
    if value is None:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("expiry must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None or parsed <= datetime.now(timezone.utc):
        raise argparse.ArgumentTypeError("expiry must include a timezone and be in the future")
    return parsed.astimezone(timezone.utc).isoformat()


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Create an isolated FraudShield evaluation tenant and issue a one-time "
            "tenant-scoped evaluation API key. This does not create a bank connection."
        )
    )
    parser.add_argument("--tenant-id", required=True, help="Opaque internal tenant ID")
    parser.add_argument("--display-name", required=True, help="Evaluation organisation label")
    parser.add_argument("--actor-id", required=True, help="Named integration/evaluation operator ID")
    parser.add_argument("--role", choices=[role.value for role in Role], default=Role.ANALYST.value)
    parser.add_argument("--label", default="local-evaluation-key")
    parser.add_argument("--expires-at", help="Optional ISO-8601 timestamp, e.g. 2026-12-01T12:00:00Z")
    args = parser.parse_args()

    store = TenantDataStore()
    store.initialize()
    expires_at = parse_expiry(args.expires_at)
    store.create_tenant(args.tenant_id, args.display_name)
    api_key = store.issue_credential(
        tenant_id=args.tenant_id,
        actor_id=args.actor_id,
        role=Role(args.role),
        label=args.label,
        expires_at=expires_at,
    )

    print("FraudShield evaluation tenant created or verified.")
    print(f"Tenant ID: {args.tenant_id}")
    print(f"Role: {args.role}")
    credential_id = store.credential_id_for_api_key(api_key)
    print(f"Credential ID: {credential_id}")
    print("API key (shown once; store in an approved secret manager):")
    print(api_key)
    print("Default expiry: 30 days unless --expires-at is supplied.")
    print("Do not commit this key, send it by email, or use it with production customer data.")


if __name__ == "__main__":
    main()
