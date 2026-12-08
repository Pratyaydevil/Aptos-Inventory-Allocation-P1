"""Check stock conservation, shard counters, and fulfilment integrity."""

import argparse
import os

import httpx
import psycopg
from psycopg.rows import dict_row


def dsn() -> str:
    return os.environ.get(
        "DATABASE_URL",
        "postgresql://aptos:aptos@localhost:5432/inventory",
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:8001")
    args = parser.parse_args()
    response = httpx.get(f"{args.url}/inventory", timeout=30)
    response.raise_for_status()
    rows = response.json()
    failures = []
    for row in rows:
        if (
            row["sold_qty"] + row["reserved_qty"] + row["physical_available"]
            != row["initial_qty"]
        ):
            failures.append(f"conservation failed: {row['sku']} @ {row['node_id']}")
        if row["physical_available"] < row["safety_stock"]:
            failures.append(f"safety stock breached: {row['sku']} @ {row['node_id']}")
        if row["reserved_qty"] < 0 or row["sold_qty"] < 0:
            failures.append(f"negative stock counter: {row['sku']} @ {row['node_id']}")

    with psycopg.connect(dsn(), row_factory=dict_row) as conn:
        invalid_shards = conn.execute(
            """
            SELECT i.sku, i.node_id
            FROM inventory AS i
            LEFT JOIN inventory_shards AS s
                ON s.sku = i.sku AND s.node_id = i.node_id
            GROUP BY i.sku, i.node_id, i.initial_qty, i.safety_stock
            HAVING COUNT(s.shard_id) <> 16
                OR COALESCE(SUM(s.capacity_qty), 0)
                    <> i.initial_qty - i.safety_stock
                OR COALESCE(SUM(s.reserved_qty + s.sold_qty), 0)
                    > COALESCE(SUM(s.capacity_qty), 0)
            """
        ).fetchall()
        failures.extend(
            f"invalid shard capacity: {row['sku']} @ {row['node_id']}"
            for row in invalid_shards
        )

        invalid_reservations = conn.execute(
            """
            SELECT s.sku, s.node_id
            FROM inventory_shards AS s
            GROUP BY s.sku, s.node_id
            HAVING COALESCE(SUM(s.reserved_qty), 0) <> (
                SELECT COALESCE(SUM(rs.quantity), 0)
                FROM reservation_shards AS rs
                JOIN reservations AS r ON r.id = rs.reservation_id
                WHERE rs.sku = s.sku AND rs.node_id = s.node_id
                  AND r.status IN ('HELD', 'CHECKOUT_PENDING')
            )
            """
        ).fetchall()
        failures.extend(
            f"reservation-to-shard mapping mismatch: {row['sku']} @ {row['node_id']}"
            for row in invalid_reservations
        )

        invalid_reservation_lines = conn.execute(
            """
            SELECT rl.reservation_id, rl.sku, rl.node_id
            FROM reservation_lines AS rl
            JOIN reservations AS r ON r.id = rl.reservation_id
            LEFT JOIN reservation_shards AS rs
                ON rs.reservation_id = rl.reservation_id
               AND rs.sku = rl.sku
               AND rs.node_id = rl.node_id
            WHERE r.status IN ('HELD', 'CHECKOUT_PENDING')
            GROUP BY rl.reservation_id, rl.sku, rl.node_id, rl.quantity
            HAVING COALESCE(SUM(rs.quantity), 0) <> rl.quantity
            """
        ).fetchall()
        failures.extend(
            f"reservation line/shard mismatch: {row['reservation_id']} "
            f"{row['sku']} @ {row['node_id']}"
            for row in invalid_reservation_lines
        )

        invalid_sales = conn.execute(
            """
            SELECT s.sku, s.node_id
            FROM inventory_shards AS s
            GROUP BY s.sku, s.node_id
            HAVING COALESCE(SUM(s.sold_qty), 0) <> (
                SELECT COALESCE(SUM(f.quantity), 0)
                FROM order_fulfilment AS f
                JOIN orders AS o ON o.id = f.order_id
                WHERE f.sku = s.sku AND f.node_id = s.node_id
                  AND o.status = 'CONFIRMED'
            )
            """
        ).fetchall()
        failures.extend(
            f"sold-to-fulfilment mismatch: {row['sku']} @ {row['node_id']}"
            for row in invalid_sales
        )

        invalid_allocations = conn.execute(
            """
            SELECT o.id, rl.sku, rl.node_id
            FROM orders AS o
            JOIN reservation_lines AS rl ON rl.reservation_id = o.reservation_id
            LEFT JOIN order_fulfilment AS f
                ON f.order_id = o.id
               AND f.sku = rl.sku
               AND f.node_id = rl.node_id
            WHERE o.status = 'CONFIRMED'
              AND f.quantity IS DISTINCT FROM rl.quantity
            UNION ALL
            SELECT o.id, f.sku, f.node_id
            FROM order_fulfilment AS f
            JOIN orders AS o ON o.id = f.order_id
            LEFT JOIN reservation_lines AS rl
                ON rl.reservation_id = o.reservation_id
               AND rl.sku = f.sku
               AND rl.node_id = f.node_id
            WHERE o.status <> 'CONFIRMED'
               OR rl.quantity IS NULL
               OR f.quantity > rl.quantity
            """
        ).fetchall()
        failures.extend(
            f"invalid order allocation: {row['id']} {row['sku']} @ {row['node_id']}"
            for row in invalid_allocations
        )
    if failures:
        raise SystemExit("\n".join(failures))
    print(
        "PASS: "
        f"{len(rows)} SKU/node positions conserve stock, preserve safety stock, "
        "and match shard, reservation, and fulfilment records"
    )


if __name__ == "__main__":
    main()
