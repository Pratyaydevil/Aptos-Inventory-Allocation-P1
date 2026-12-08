from __future__ import annotations

import asyncio
import logging
import uuid

from app.db import connection
from app.payments import charge_or_reconcile

logger = logging.getLogger(__name__)


def _release_reservation(conn, reservation_id: uuid.UUID, status: str) -> None:
    conn.execute(
        """
        UPDATE inventory_shards AS s
        SET reserved_qty = s.reserved_qty - lines.quantity
        FROM (
            SELECT sku, node_id, shard_id, quantity
            FROM reservation_shards WHERE reservation_id = %s
        ) AS lines
        WHERE s.sku = lines.sku
          AND s.node_id = lines.node_id
          AND s.shard_id = lines.shard_id
        """,
        (reservation_id,),
    )
    conn.execute(
        "DELETE FROM reservation_shards WHERE reservation_id = %s",
        (reservation_id,),
    )
    conn.execute(
        "UPDATE reservations SET status = %s WHERE id = %s",
        (status, reservation_id),
    )


def _expire_holds() -> None:
    with connection() as conn:
        rows = conn.execute(
            """
            SELECT id FROM reservations
            WHERE status = 'HELD' AND expires_at <= now()
            ORDER BY expires_at
            LIMIT 50
            FOR UPDATE SKIP LOCKED
            """
        ).fetchall()
        for row in rows:
            _release_reservation(conn, row["id"], "EXPIRED")


def _process_one_order() -> bool:
    with connection() as conn:
        order = conn.execute(
            """
            SELECT id, reservation_id, status
            FROM orders
            WHERE status IN ('CHECKOUT_PENDING', 'PAYMENT_UNKNOWN')
            ORDER BY created_at
            LIMIT 1
            """
        ).fetchone()
    if order is None:
        return False

    outcome = charge_or_reconcile(order["id"])

    with connection() as conn:
        current = conn.execute(
            """
            SELECT id, reservation_id, status
            FROM orders
            WHERE id = %s
            FOR UPDATE
            """,
            (order["id"],),
        ).fetchone()
        if current is None or current["status"] not in {
            "CHECKOUT_PENDING",
            "PAYMENT_UNKNOWN",
        }:
            return True

        if outcome == "UNKNOWN":
            conn.execute(
                "UPDATE orders SET status = 'PAYMENT_UNKNOWN', updated_at = now() WHERE id = %s",
                (current["id"],),
            )
        elif outcome == "DECLINED":
            reservation = conn.execute(
                "SELECT status FROM reservations WHERE id = %s",
                (current["reservation_id"],),
            ).fetchone()
            if reservation["status"] in {"CHECKOUT_PENDING", "HELD"}:
                _release_reservation(
                    conn, current["reservation_id"], "RELEASED"
                )
            conn.execute(
                "UPDATE orders SET status = 'PAYMENT_DECLINED', updated_at = now() WHERE id = %s",
                (current["id"],),
            )
        else:
            reservation = conn.execute(
                "SELECT status FROM reservations WHERE id = %s",
                (current["reservation_id"],),
            ).fetchone()
            if reservation["status"] in {"CHECKOUT_PENDING", "HELD"}:
                conn.execute(
                    """
                    INSERT INTO order_fulfilment (order_id, sku, node_id, quantity)
                    SELECT %s, sku, node_id, quantity
                    FROM reservation_lines WHERE reservation_id = %s
                    ON CONFLICT (order_id, sku, node_id) DO NOTHING
                    """,
                    (current["id"], current["reservation_id"]),
                )
                conn.execute(
                    """
                    UPDATE inventory_shards AS s
                    SET reserved_qty = s.reserved_qty - lines.quantity,
                        sold_qty = s.sold_qty + lines.quantity
                    FROM (
                        SELECT sku, node_id, shard_id, quantity
                        FROM reservation_shards WHERE reservation_id = %s
                    ) AS lines
                    WHERE s.sku = lines.sku
                      AND s.node_id = lines.node_id
                      AND s.shard_id = lines.shard_id
                    """,
                    (current["reservation_id"],),
                )
                conn.execute(
                    "DELETE FROM reservation_shards WHERE reservation_id = %s",
                    (current["reservation_id"],),
                )
                conn.execute(
                    "UPDATE reservations SET status = 'CONSUMED' WHERE id = %s",
                    (current["reservation_id"],),
                )
            conn.execute(
                "UPDATE orders SET status = 'CONFIRMED', updated_at = now() WHERE id = %s",
                (current["id"],),
            )
    return True


async def run_worker(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await asyncio.to_thread(_expire_holds)
            found = await asyncio.to_thread(_process_one_order)
            await asyncio.sleep(0.1 if found else 0.5)
        except Exception:
            logger.exception("Background saga worker iteration failed")
            await asyncio.sleep(1)
