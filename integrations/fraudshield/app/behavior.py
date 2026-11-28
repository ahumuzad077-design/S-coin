from __future__ import annotations
import os, sqlite3, statistics
from datetime import datetime
from pathlib import Path
from fastapi import APIRouter, HTTPException

router = APIRouter()
BASE = Path(__file__).resolve().parent.parent
DB_PATH = os.getenv("FRAUDSTOP_DB", str(BASE / "fraudstop.db"))

@router.get("/api/transactions/{tx_id}/context")
def transaction_context(tx_id: str):
    """Compare a supplied transaction with available prior records for that customer reference."""
    c = sqlite3.connect(DB_PATH)
    c.row_factory = sqlite3.Row
    current = c.execute("SELECT id, ts, customer_ref, amount, channel, velocity_1h, new_beneficiary FROM transactions WHERE id=?", (tx_id,)).fetchone()
    if not current:
        c.close()
        raise HTTPException(404, "Transaction not found")
    history = c.execute(
        "SELECT id, ts, amount, channel FROM transactions WHERE customer_ref=? AND id<>? AND ts<=? ORDER BY ts DESC",
        (current["customer_ref"], tx_id, current["ts"])
    ).fetchall()
    # Surface evidence sufficiency rather than presenting a small sample as a reliable learned model.
    amounts = [int(x["amount"]) for x in history]
    count = len(amounts)
    baseline = int(statistics.median(amounts)) if amounts else None
    amount = int(current["amount"])
    ratio = round(amount / baseline, 2) if baseline and baseline > 0 else None
    if count < 2:
        confidence = "INSUFFICIENT_HISTORY"
        interpretation = "Not enough prior transactions to estimate a reliable customer baseline."
    elif ratio is not None and ratio >= 3:
        confidence = "REVIEW_DEVIATION"
        interpretation = "Amount is at least three times the available prior-record median; review context, not proof of fraud."
    elif ratio is not None and ratio >= 1.8:
        confidence = "POTENTIAL_DEVIATION"
        interpretation = "Amount is materially above the available prior-record median; check customer context and data completeness."
    else:
        confidence = "NO_STRONG_DEVIATION_IN_SAMPLE"
        interpretation = "No strong amount deviation is visible in this small sample; this does not establish that the transaction is safe."
    c.close()
    return {
        "mode": "supplied-transaction-records",
        "transaction_id": tx_id,
        "customer_ref": current["customer_ref"],
        "current_amount_ugx": amount,
        "prior_records_available": count,
        "prior_amount_median_ugx": baseline,
        "amount_to_prior_median_ratio": ratio,
        "prior_records": [{"id": x["id"], "ts": x["ts"], "amount_ugx": int(x["amount"]), "channel": x["channel"]} for x in history],
        "context_status": confidence,
        "interpretation": interpretation,
        "method": "Median of available prior records for this customer; not a trained or calibrated behavioural model."
    }
