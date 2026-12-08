from __future__ import annotations

import hashlib
import uuid

from app.db import connection


def _simulated_result(order_id: uuid.UUID) -> tuple[str, bool]:
    value = int.from_bytes(
        hashlib.sha256(str(order_id).encode("ascii")).digest()[:8], "big"
    ) / (2**64)
    if value < 0.05:
        # A timed-out request may have charged or declined at the provider.
        outcome = "CHARGED" if (value * 20) % 1 < 0.5 else "DECLINED"
        return outcome, True
    if value < 0.20:
        return "DECLINED", False
    return "CHARGED", False


def charge_or_reconcile(order_id: uuid.UUID) -> str:
    """Idempotent mock provider: UNKNOWN is resolved by a later status query."""
    outcome, timed_out = _simulated_result(order_id)
    with connection() as conn:
        conn.execute(
            """
            INSERT INTO mock_payments (order_id, outcome, timed_out, visible_after)
            VALUES (%s, %s, %s, now() + CASE WHEN %s THEN interval '2 seconds' ELSE interval '0 seconds' END)
            ON CONFLICT (order_id) DO NOTHING
            """,
            (order_id, outcome, timed_out, timed_out),
        )
        payment = conn.execute(
            """
            SELECT outcome, timed_out, visible_after <= now() AS resolved
            FROM mock_payments WHERE order_id = %s
            """,
            (order_id,),
        ).fetchone()
    if payment["timed_out"] and not payment["resolved"]:
        return "UNKNOWN"
    return payment["outcome"]
