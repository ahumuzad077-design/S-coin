from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.tenant_store import TenantDataStore  # noqa: E402


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Revoke a tenant-scoped FraudShield evaluation API credential."
    )
    parser.add_argument("--credential-id", required=True)
    args = parser.parse_args()

    store = TenantDataStore()
    store.initialize()
    if not store.revoke_credential(args.credential_id):
        raise SystemExit("No active credential found for that credential ID.")
    print("Credential revoked. The key can no longer authenticate.")


if __name__ == "__main__":
    main()
