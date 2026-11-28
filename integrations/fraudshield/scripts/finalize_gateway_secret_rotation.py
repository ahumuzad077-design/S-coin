from __future__ import annotations

import os
import sys
from pathlib import Path

import argparse

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.tenant_store import TenantDataStore  # noqa: E402
from app.gateway import (  # noqa: E402
    finalize_gateway_secret_rotation,
    gateway_secret_fingerprint,
    secret_environment_name,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Finalize an HMAC rotation after the candidate becomes the runtime primary secret."
    )
    parser.add_argument("--connector-id", required=True)
    parser.add_argument("--actor-id", required=True, help="Named platform operator finalizing the rotation")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    primary_env = secret_environment_name(args.connector_id)
    promoted_secret = os.getenv(primary_env, "")
    if len(promoted_secret.encode("utf-8")) < 32:
        raise SystemExit(
            f"Promoted primary secret is unavailable or too short in {primary_env}. "
            "Load the new primary secret into this secured operator process first."
        )

    store = TenantDataStore()
    store.initialize()
    try:
        result = finalize_gateway_secret_rotation(
            store,
            connector_id=args.connector_id,
            actor_id=args.actor_id,
            promoted_secret_fingerprint=gateway_secret_fingerprint(promoted_secret),
        )
    except ValueError as exc:
        raise SystemExit(f"Rotation finalization refused: {exc}") from None

    print("Gateway secret rotation finalized and audited.")
    print(f"Connector ID: {result['connector_id']}")
    print(f"Active key version: {result['active_key_version']}")
    print(f"Last rotated at: {result['last_secret_rotated_at']}")
    print("The previous key version has been retired by the gateway metadata.")
    print("Confirm the old secret is removed from the runtime secret manager and the _NEXT slot is empty.")
    print("No secret values were printed or returned.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
