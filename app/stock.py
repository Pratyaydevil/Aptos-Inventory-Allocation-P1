from __future__ import annotations

import hashlib
import uuid


SHARD_COUNT = 16


class ShardContention(Exception):
    """Raised when all currently available shards are locked by other writes."""


class ShardOutOfStock(Exception):
    """Raised when the requested quantity exceeds the remaining shard capacity."""


def split_online_capacity(
    initial_qty: int, safety_stock: int, shard_count: int = SHARD_COUNT
) -> list[int]:
    if shard_count <= 0:
        raise ValueError("shard_count must be positive")
    if initial_qty < 0:
        raise ValueError("initial_qty must be nonnegative")
    if safety_stock < 0 or safety_stock > initial_qty:
        raise ValueError("safety_stock must be between zero and initial_qty")

    online_capacity = initial_qty - safety_stock
    base, remainder = divmod(online_capacity, shard_count)
    return [
        base + (1 if shard_id < remainder else 0)
        for shard_id in range(shard_count)
    ]


def initialize_position_shards(
    conn, sku: str, node_id: str, initial_qty: int, safety_stock: int
) -> None:
    capacities = split_online_capacity(initial_qty, safety_stock)
    with conn.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO inventory_shards
                (sku, node_id, shard_id, capacity_qty)
            VALUES (%s, %s, %s, %s)
            """,
            [
                (sku, node_id, shard_id, capacity)
                for shard_id, capacity in enumerate(capacities)
            ],
        )


def reserve_shard_capacity(
    conn,
    reservation_id: uuid.UUID,
    sku: str,
    node_id: str,
    quantity: int,
) -> dict[int, int]:
    if quantity <= 0:
        raise ValueError("quantity must be positive")

    start_material = f"{reservation_id}:{sku}:{node_id}".encode("utf-8")
    start_shard = int.from_bytes(
        hashlib.sha256(start_material).digest()[:4], "big"
    ) % SHARD_COUNT
    remaining = quantity
    allocations: dict[int, int] = {}

    while remaining:
        shard = conn.execute(
            """
            SELECT shard_id, capacity_qty, reserved_qty, sold_qty
            FROM inventory_shards
            WHERE sku = %s AND node_id = %s
              AND reserved_qty + sold_qty < capacity_qty
            ORDER BY CASE
                WHEN shard_id >= %s THEN shard_id - %s
                ELSE shard_id + %s - %s
            END
            LIMIT 1
            FOR UPDATE SKIP LOCKED
            """,
            (
                sku,
                node_id,
                start_shard,
                start_shard,
                SHARD_COUNT,
                start_shard,
            ),
        ).fetchone()
        if shard is None:
            total_available = conn.execute(
                """
                SELECT COALESCE(
                    SUM(capacity_qty - reserved_qty - sold_qty), 0
                ) AS available
                FROM inventory_shards
                WHERE sku = %s AND node_id = %s
                """,
                (sku, node_id),
            ).fetchone()["available"]
            if total_available < remaining:
                raise ShardOutOfStock(
                    f"Insufficient shard capacity for {sku} at {node_id}"
                )
            raise ShardContention(
                f"All available shards are locked for {sku} at {node_id}"
            )

        available = (
            shard["capacity_qty"] - shard["reserved_qty"] - shard["sold_qty"]
        )
        allocated = min(remaining, available)
        conn.execute(
            """
            UPDATE inventory_shards
            SET reserved_qty = reserved_qty + %s
            WHERE sku = %s AND node_id = %s AND shard_id = %s
            """,
            (allocated, sku, node_id, shard["shard_id"]),
        )
        allocations[shard["shard_id"]] = (
            allocations.get(shard["shard_id"], 0) + allocated
        )
        remaining -= allocated

    return allocations
