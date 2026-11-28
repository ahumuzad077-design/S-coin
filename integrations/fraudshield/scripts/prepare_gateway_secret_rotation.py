from __future__ import annotations

import argparse
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.tenant_store import TenantDataStore  # noqa: E402
from app.gateway import (  # noqa: E402
    gateway_secret_fingerprint,
    get_active_connector,
    next_secret_environment_name,
    utc_now,
    prepare_gateway_secret_rotation,
    secret_environment_name,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Prepare an audited, time-bounded HMAC secret rotation for a sandbox connector."
    )
    parser.add_argument("--connector-id", required=True)
    parser.add_argument("--actor-id", required=True, help="Named platform operator performing the rotation")
    parser.add_argument(
        "--overlap-minutes",
        type=int,
        default=1440,
        help="Maximum overlap window in minutes (5–1440; default 1440)",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    primary_env = secret_environment_name(args.connector_id)
    next_env = next_secret_environment_name(args.connector_id)
    current_secret = os.getenv(primary_env, "")
    if len(current_secret.encode("utf-8")) < 32:
        raise SystemExit(
            f"Current primary secret is unavailable or too short in {primary_env}. "
            "Load the active runtime secret into this secured operator process first."
        )
    store = TenantDataStore()
    store.initialize()
    connector = get_active_connector(store, args.connector_id)
    if connector is None:
        raise SystemExit(
            "Active, unexpired connector not found. Use the same FRAUDSTOP_DB as the running gateway."
        )
    rotation_expires_at = connector.get("rotation_expires_at")
    if (
        connector.get("next_secret_version")
        and rotation_expires_at
        and rotation_expires_at > utc_now().isoformat()
    ):
        raise SystemExit(
            "A connector key rotation is already pending. Complete or wait for the existing overlap before preparing another."
        )

    # If a prior overlap has expired, the operator may replace the stale _NEXT
    # slot with a fresh one-time candidate; the gateway no longer accepts it.
    candidate = secrets.token_urlsafe(48)
    try:
        rotation = prepare_gateway_secret_rotation(
            store,
            connector_id=args.connector_id,
            actor_id=args.actor_id,
            active_secret_fingerprint=gateway_secret_fingerprint(current_secret),
            candidate_secret_fingerprint=gateway_secret_fingerprint(candidate),
            overlap_minutes=args.overlap_minutes,
        )
    except ValueError as exc:
        raise SystemExit(f"Rotation preparation refused: {exc}") from None

    print("Gateway secret rotation prepared and audited.")
    print(f"Connector ID: {rotation['connector_id']}")
    print(f"Active key version: {rotation['active_key_version']}")
    print(f"Candidate key version: {rotation['candidate_key_version']}")
    print(f"Temporary secret environment variable: {next_env}")
    print(f"Overlap expires at: {rotation['rotation_expires_at']}")
    print("ONE-TIME CANDIDATE SECRET (copy directly to the authorised runtime secret manager):")
    print(candidate)
    print()
    print("Next steps:")
    print(f"1. Add the candidate as {next_env}; keep {primary_env} unchanged.")
    print("2. Have the bank's adapter operator switch to the candidate and verify a signed sandbox event.")
    print("3. Before the overlap expires, copy the candidate into the primary slot but KEEP _NEXT set to the same candidate; reload the gateway.")
    print("4. Run scripts/finalize_gateway_secret_rotation.py while the candidate remains in both the primary and _NEXT slots.")
    print("5. Only after finalization succeeds, remove _NEXT and reload the gateway again.")
    print("The application database stores only SHA-256 fingerprints and lifecycle metadata, never either raw secret.")
    print("Do not commit, email, or paste either secret into chat.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
