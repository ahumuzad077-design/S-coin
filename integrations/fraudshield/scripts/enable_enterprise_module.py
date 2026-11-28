from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.core.tenant_store import tenant_store  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Enable the Enterprise Shield evaluation module for an existing tenant."
    )
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--actor-id", required=True)
    args = parser.parse_args()

    tenant_id = args.tenant_id.strip()
    actor_id = args.actor_id.strip()
    if not tenant_id or not actor_id:
        parser.error("tenant-id and actor-id must not be blank")

    now = datetime.now(timezone.utc).isoformat()
    connection = tenant_store.connect()
    try:
        connection.execute("BEGIN IMMEDIATE")
        tenant = connection.execute(
            "SELECT status FROM enterprise_tenants WHERE tenant_id=?",
            (tenant_id,),
        ).fetchone()
        if tenant is None or tenant["status"] != "active":
            raise SystemExit("Active tenant not found; no module entitlement changed.")

        connection.execute(
            """
            INSERT INTO enterprise_tenant_modules(
                tenant_id, module_key, enabled, enabled_at
            ) VALUES(?, 'enterprise', 1, ?)
            ON CONFLICT(tenant_id, module_key) DO UPDATE SET
                enabled=1, enabled_at=excluded.enabled_at
            """,
            (tenant_id, now),
        )
        connection.execute(
            """
            INSERT INTO enterprise_tenant_audit(
                tenant_id, actor_id, action, entity_ref, occurred_at, details_json
            ) VALUES(?, ?, 'MODULE_ENABLED', ?, ?, ?)
            """,
            (
                tenant_id,
                actor_id,
                str(uuid4()),
                now,
                json.dumps({"module_key": "enterprise", "environment": "local_evaluation"}),
            ),
        )
        connection.commit()
        print(f"Enabled Enterprise Shield for evaluation tenant: {tenant_id}")
        return 0
    except Exception:
        if connection.in_transaction:
            connection.rollback()
        raise
    finally:
        connection.close()


if __name__ == "__main__":
    raise SystemExit(main())
