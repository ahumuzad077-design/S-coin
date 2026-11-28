from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.tenant_store import TenantDataStore  # noqa: E402
from app.core.tenancy import Role  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Bootstrap the first Fraud Shield platform administrator for local development."
    )
    parser.add_argument("--actor-id", required=True, help="Named operations administrator identity")
    parser.add_argument("--label", default="initial-platform-admin")
    parser.add_argument("--tenant-id", default="fraudshield-platform")
    args = parser.parse_args()

    store = TenantDataStore()
    store.initialize()
    store.create_tenant(args.tenant_id, "Fraud Shield Platform Operations")
    api_key = store.issue_credential(
        tenant_id=args.tenant_id,
        actor_id=args.actor_id,
        role=Role.PLATFORM_ADMIN,
        label=args.label,
    )
    credential_id = store.credential_id_for_api_key(api_key)
    print("Fraud Shield platform administrator bootstrapped.")
    print(f"Credential ID: {credential_id}")
    print("Sandbox/evaluation API key (shown once):")
    print(api_key)
    print("Store it in a secret manager. Do not commit or share it.")
    print("This development credential is not a production administrator identity.")


if __name__ == "__main__":
    main()
