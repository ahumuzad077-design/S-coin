from __future__ import annotations

import os
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any

from fastapi import APIRouter

router = APIRouter()
BASE = Path(__file__).resolve().parent.parent
DB_PATH = os.getenv("FRAUDSTOP_DB", str(BASE / "fraudstop.db"))


@router.get("/api/network")
def network_analysis() -> dict[str, Any]:
    """Relationship analysis over records supplied by a connected transaction source."""
    connection = sqlite3.connect(DB_PATH, timeout=10)
    connection.row_factory = sqlite3.Row
    try:
        rows = [
            dict(row)
            for row in connection.execute(
                "SELECT id, customer_ref, beneficiary_ref, amount, ts, channel, score, band, decision "
                "FROM transactions ORDER BY ts DESC"
            ).fetchall()
        ]
    finally:
        connection.close()

    beneficiaries: dict[str, set[str]] = defaultdict(set)
    transactions_by_beneficiary: dict[str, list[dict[str, Any]]] = defaultdict(list)
    nodes: dict[str, dict[str, str]] = {}
    edges: list[dict[str, str]] = []

    def add_node(key: str, kind: str, label: str) -> None:
        nodes.setdefault(key, {"id": key, "type": kind, "label": label})

    for row in rows:
        customer_ref = row.get("customer_ref")
        beneficiary_ref = row.get("beneficiary_ref")
        transaction_id = row["id"]
        customer_node = f"customer:{customer_ref}" if customer_ref else None
        transaction_node = f"transaction:{transaction_id}"
        add_node(transaction_node, "transaction", transaction_id)

        if customer_node:
            add_node(customer_node, "customer", str(customer_ref))
            edges.append({"source": customer_node, "target": transaction_node, "relationship": "initiated"})

        # Missing or blank beneficiary IDs are not evidence of a shared relationship.
        if isinstance(beneficiary_ref, str) and beneficiary_ref.strip():
            beneficiary_node = f"beneficiary:{beneficiary_ref}"
            add_node(beneficiary_node, "beneficiary", beneficiary_ref)
            edges.append({"source": transaction_node, "target": beneficiary_node, "relationship": "paid"})
            if customer_ref:
                beneficiaries[beneficiary_ref].add(str(customer_ref))
            transactions_by_beneficiary[beneficiary_ref].append(row)

    patterns = []
    for beneficiary_ref, customer_refs in beneficiaries.items():
        if len(customer_refs) > 1:
            related = transactions_by_beneficiary[beneficiary_ref]
            patterns.append({
                "type": "SHARED_BENEFICIARY",
                "severity": "REVIEW",
                "entity": beneficiary_ref,
                "customer_count": len(customer_refs),
                "transaction_count": len(related),
                "customer_refs": sorted(customer_refs),
                "transaction_refs": sorted({row["id"] for row in related}),
                "total_amount_ugx": sum(int(row["amount"] or 0) for row in related),
                "explanation": "This beneficiary identifier is linked to multiple customer references. Shared beneficiaries can be legitimate; review context before escalation.",
            })

    return {
        "mode": "NO_TRANSACTION_SOURCE" if not rows else "UNVERIFIED_TRANSACTION_DATA",
        "method": "Exact-identifier relationship mapping only; no identity inference or probabilistic graph model.",
        "message": "No transaction source is connected; no relationship data is available." if not rows else "Relationships reflect input records and are not proof of fraud.",
        "summary": {
            "customer_nodes": sum(node["type"] == "customer" for node in nodes.values()),
            "beneficiary_nodes": sum(node["type"] == "beneficiary" for node in nodes.values()),
            "transaction_nodes": sum(node["type"] == "transaction" for node in nodes.values()),
            "relationship_edges": len(edges),
            "shared_beneficiary_patterns": len(patterns),
        },
        "patterns": patterns,
        "nodes": list(nodes.values()),
        "edges": edges,
    }
