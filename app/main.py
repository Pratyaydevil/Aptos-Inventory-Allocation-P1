from __future__ import annotations

import asyncio
import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated

import psycopg
from fastapi import FastAPI, Header, HTTPException, Response
from pydantic import BaseModel, Field
from psycopg.types.json import Jsonb

from app.allocation import allocate
from app.db import connection
from app.explanations import build_allocation_explanation
from app.stock import (
    SHARD_COUNT,
    ShardContention,
    ShardOutOfStock,
    initialize_position_shards,
    reserve_shard_capacity,
)
from app.worker import run_worker

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


class CartLine(BaseModel):
    sku: str = Field(min_length=1, max_length=80)
    quantity: int = Field(gt=0, le=1000)


class ReservationRequest(BaseModel):
    lines: list[CartLine] = Field(min_length=1, max_length=50)


class CheckoutRequest(BaseModel):
    reservation_id: uuid.UUID


class InventoryNode(BaseModel):
    node_id: str = Field(min_length=1, max_length=80)
    distance_km: float = Field(ge=0)


class InventoryItem(BaseModel):
    sku: str = Field(min_length=1, max_length=80)
    node_id: str = Field(min_length=1, max_length=80)
    quantity: int = Field(ge=0)
    safety_stock: int = Field(default=0, ge=0)


class InventorySeed(BaseModel):
    nodes: list[InventoryNode] = Field(min_length=1)
    stock: list[InventoryItem] = Field(min_length=1)


@asynccontextmanager
async def lifespan(app: FastAPI):
    schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
    statements = [statement.strip() for statement in schema.split(";") if statement.strip()]
    for attempt in range(30):
        try:
            with connection() as conn:
                conn.execute("SELECT pg_advisory_xact_lock(8613020401)")
                for statement in statements:
                    conn.execute(statement)
                invalid_position = conn.execute(
                    """
                    SELECT i.sku, i.node_id
                    FROM inventory AS i
                    LEFT JOIN inventory_shards AS s
                        ON s.sku = i.sku AND s.node_id = i.node_id
                    GROUP BY i.sku, i.node_id, i.initial_qty, i.safety_stock
                    HAVING COUNT(s.shard_id) <> %s
                        OR COALESCE(SUM(s.capacity_qty), 0)
                            <> i.initial_qty - i.safety_stock
                        OR COALESCE(SUM(s.reserved_qty + s.sold_qty), 0)
                            > COALESCE(SUM(s.capacity_qty), 0)
                    LIMIT 1
                    """,
                    (SHARD_COUNT,),
                ).fetchone()
                if invalid_position:
                    raise RuntimeError(
                        "Invalid inventory shard layout for "
                        f"{invalid_position['sku']} at {invalid_position['node_id']}"
                    )

                invalid_reservation = conn.execute(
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
                    LIMIT 1
                    """
                ).fetchone()
                if invalid_reservation:
                    raise RuntimeError(
                        "Inventory shard reservation mapping is inconsistent for "
                        f"{invalid_reservation['sku']} at "
                        f"{invalid_reservation['node_id']}"
                    )

                invalid_reservation_line = conn.execute(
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
                    LIMIT 1
                    """
                ).fetchone()
                if invalid_reservation_line:
                    raise RuntimeError(
                        "Reservation shard quantities are inconsistent for "
                        f"{invalid_reservation_line['reservation_id']} "
                        f"{invalid_reservation_line['sku']} at "
                        f"{invalid_reservation_line['node_id']}"
                    )

                invalid_sale = conn.execute(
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
                    LIMIT 1
                    """
                ).fetchone()
                if invalid_sale:
                    raise RuntimeError(
                        "Inventory shard sales do not match confirmed fulfilment for "
                        f"{invalid_sale['sku']} at {invalid_sale['node_id']}"
                    )
            break
        except psycopg.OperationalError:
            if attempt == 29:
                raise
            await asyncio.sleep(1)
    stop = asyncio.Event()
    worker = asyncio.create_task(run_worker(stop))
    app.state.worker_stop = stop
    app.state.worker = worker
    yield
    stop.set()
    await worker


app = FastAPI(title="Aptos Inventory Reservation", version="1.0.0", lifespan=lifespan)


def _idempotency_result(conn, key: str, operation: str):
    row = conn.execute(
        """
        INSERT INTO idempotency_keys (key, operation, status_code, response)
        VALUES (%s, %s, 0, '{}'::jsonb)
        ON CONFLICT (key) DO NOTHING
        RETURNING key
        """,
        (key, operation),
    ).fetchone()
    if row:
        return None
    existing = conn.execute(
        "SELECT operation, status_code, response FROM idempotency_keys WHERE key = %s FOR UPDATE",
        (key,),
    ).fetchone()
    if existing["operation"] != operation:
        raise HTTPException(409, detail={"code": "IDEMPOTENCY_KEY_REUSED"})
    return existing["status_code"], existing["response"]


def _complete_idempotency(conn, key: str, status_code: int, body: dict) -> None:
    conn.execute(
        "UPDATE idempotency_keys SET status_code = %s, response = %s WHERE key = %s",
        (status_code, Jsonb(body), key),
    )


@app.get("/health")
def health():
    with connection() as conn:
        conn.execute("SELECT 1")
    return {"status": "ok"}


@app.post("/inventory", status_code=201)
def seed_inventory(
    request: InventorySeed,
    response: Response,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)],
):
    requested_node_ids = {node.node_id for node in request.nodes}
    if any(item.node_id not in requested_node_ids for item in request.stock):
        raise HTTPException(422, detail={"code": "STOCK_NODE_NOT_PROVIDED"})
    try:
        with connection() as conn:
            replay = _idempotency_result(conn, idempotency_key, "inventory")
            if replay:
                response.status_code = replay[0]
                return replay[1]
            for node in request.nodes:
                conn.execute(
                    """
                    INSERT INTO nodes (id, distance_km) VALUES (%s, %s)
                    ON CONFLICT (id) DO UPDATE SET distance_km = EXCLUDED.distance_km
                    """,
                    (node.node_id, node.distance_km),
                )
            for item in request.stock:
                if item.safety_stock > item.quantity:
                    body = {"detail": {"code": "SAFETY_STOCK_EXCEEDS_STOCK"}}
                    _complete_idempotency(conn, idempotency_key, 422, body)
                    response.status_code = 422
                    return body
                conn.execute(
                    """
                    INSERT INTO inventory (sku, node_id, initial_qty, safety_stock)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (sku, node_id) DO NOTHING
                    """,
                    (item.sku, item.node_id, item.quantity, item.safety_stock),
                )
                conn.execute(
                    """
                    SELECT sku FROM inventory
                    WHERE sku = %s AND node_id = %s
                    FOR UPDATE
                    """,
                    (item.sku, item.node_id),
                ).fetchone()
                shards = conn.execute(
                    """
                    SELECT shard_id, reserved_qty, sold_qty
                    FROM inventory_shards
                    WHERE sku = %s AND node_id = %s
                    ORDER BY shard_id
                    FOR UPDATE
                    """,
                    (item.sku, item.node_id),
                ).fetchall()
                if any(shard["reserved_qty"] or shard["sold_qty"] for shard in shards):
                    body = {"detail": {"code": "INVENTORY_ALREADY_IN_USE"}}
                    _complete_idempotency(conn, idempotency_key, 409, body)
                    response.status_code = 409
                    return body
                conn.execute(
                    """
                    UPDATE inventory
                    SET initial_qty = %s, safety_stock = %s,
                        reserved_qty = 0, sold_qty = 0
                    WHERE sku = %s AND node_id = %s
                    """,
                    (item.quantity, item.safety_stock, item.sku, item.node_id),
                )
                conn.execute(
                    "DELETE FROM inventory_shards WHERE sku = %s AND node_id = %s",
                    (item.sku, item.node_id),
                )
                initialize_position_shards(
                    conn,
                    item.sku,
                    item.node_id,
                    item.quantity,
                    item.safety_stock,
                )
            body = {"nodes": len(request.nodes), "stock_rows": len(request.stock)}
            _complete_idempotency(conn, idempotency_key, 201, body)
            return body
    except psycopg.Error as error:
        logger.exception("Inventory seed failed")
        raise HTTPException(500, detail={"code": "DATABASE_ERROR"}) from error


@app.post("/reservations", status_code=201)
def create_reservation(
    request: ReservationRequest,
    response: Response,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)],
):
    demand: dict[str, int] = {}
    for line in request.lines:
        demand[line.sku] = demand.get(line.sku, 0) + line.quantity

    try:
        max_attempts = 8
        for attempt in range(max_attempts):
            try:
                with connection() as conn:
                    replay = _idempotency_result(conn, idempotency_key, "reservation")
                    if replay:
                        response.status_code = replay[0]
                        return replay[1]
                    rows = conn.execute(
                        """
                        SELECT i.sku, i.node_id,
                               COALESCE(
                                   SUM(s.capacity_qty - s.reserved_qty - s.sold_qty),
                                   0
                               )::INTEGER AS capacity,
                               n.distance_km
                        FROM inventory AS i
                        JOIN nodes AS n ON n.id = i.node_id
                        LEFT JOIN inventory_shards AS s
                            ON s.sku = i.sku AND s.node_id = i.node_id
                        WHERE i.sku = ANY(%s)
                        GROUP BY i.sku, i.node_id, n.distance_km
                        ORDER BY i.sku, i.node_id
                        """,
                        (list(demand),),
                    ).fetchall()
                    capacity = {sku: {} for sku in demand}
                    distances = {}
                    for row in rows:
                        capacity[row["sku"]][row["node_id"]] = row["capacity"]
                        distances[row["node_id"]] = row["distance_km"]
                    allocation = allocate(demand, capacity, distances)
                    if allocation is None:
                        body = {"detail": {"code": "OUT_OF_STOCK"}}
                        _complete_idempotency(conn, idempotency_key, 409, body)
                        response.status_code = 409
                        return body

                    reservation_id = uuid.uuid4()
                    explanation = build_allocation_explanation(
                        demand, capacity, distances, allocation
                    )
                    conn.execute(
                        """
                        INSERT INTO reservations
                            (id, status, expires_at, allocation_explanation)
                        VALUES (%s, 'HELD', now() + interval '5 minutes', %s)
                        """,
                        (reservation_id, Jsonb(explanation)),
                    )
                    for sku, node_quantities in allocation.quantities.items():
                        for node_id, quantity in node_quantities.items():
                            conn.execute(
                                """
                                INSERT INTO reservation_lines
                                    (reservation_id, sku, node_id, quantity)
                                VALUES (%s, %s, %s, %s)
                                """,
                                (reservation_id, sku, node_id, quantity),
                            )
                            shard_allocations = reserve_shard_capacity(
                                conn, reservation_id, sku, node_id, quantity
                            )
                            for shard_id, shard_quantity in shard_allocations.items():
                                conn.execute(
                                    """
                                    INSERT INTO reservation_shards
                                        (reservation_id, sku, node_id, shard_id, quantity)
                                    VALUES (%s, %s, %s, %s, %s)
                                    """,
                                    (
                                        reservation_id,
                                        sku,
                                        node_id,
                                        shard_id,
                                        shard_quantity,
                                    ),
                                )
                    body = {
                        "reservation_id": str(reservation_id),
                        "status": "HELD",
                        "expires_in_seconds": 300,
                        "hold_placement": allocation.quantities,
                        "shipments": allocation.shipments,
                        "total_distance_km": allocation.total_distance_km,
                        "optimizer": {
                            "optimal": allocation.optimal,
                            "searched_states": allocation.searched_states,
                        },
                    }
                    _complete_idempotency(conn, idempotency_key, 201, body)
                    return body
            except ShardOutOfStock:
                if attempt + 1 == max_attempts:
                    break
            except ShardContention:
                if attempt + 1 == max_attempts:
                    break
            time.sleep(0.005 * (attempt + 1))

        with connection() as conn:
            replay = _idempotency_result(conn, idempotency_key, "reservation")
            if replay:
                response.status_code = replay[0]
                return replay[1]
            body = {"detail": {"code": "INVENTORY_BUSY"}}
            _complete_idempotency(conn, idempotency_key, 503, body)
            response.status_code = 503
            return body
    except HTTPException:
        raise
    except psycopg.Error as error:
        logger.exception("Reservation creation failed")
        raise HTTPException(500, detail={"code": "DATABASE_ERROR"}) from error


@app.get("/reservations/{reservation_id}/explanation")
def get_reservation_explanation(reservation_id: uuid.UUID):
    with connection() as conn:
        reservation = conn.execute(
            """
            SELECT status, allocation_explanation
            FROM reservations
            WHERE id = %s
            """,
            (reservation_id,),
        ).fetchone()
    if reservation is None:
        raise HTTPException(404, detail={"code": "RESERVATION_NOT_FOUND"})
    if reservation["allocation_explanation"] is None:
        raise HTTPException(
            409, detail={"code": "ALLOCATION_EXPLANATION_UNAVAILABLE"}
        )
    return {
        "reservation_id": str(reservation_id),
        "reservation_status": reservation["status"],
        "explanation": reservation["allocation_explanation"],
    }


@app.post("/checkout", status_code=201)
def checkout(
    request: CheckoutRequest,
    response: Response,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=200)],
):
    try:
        with connection() as conn:
            replay = _idempotency_result(conn, idempotency_key, "checkout")
            if replay:
                response.status_code = replay[0]
                return replay[1]
            reservation = conn.execute(
                """
                SELECT id FROM reservations
                WHERE id = %s AND status = 'HELD' AND expires_at > now()
                FOR UPDATE
                """,
                (request.reservation_id,),
            ).fetchone()
            if reservation is None:
                body = {"detail": {"code": "RESERVATION_NOT_ACTIVE"}}
                _complete_idempotency(conn, idempotency_key, 409, body)
                response.status_code = 409
                return body
            order_id = uuid.uuid4()
            conn.execute(
                """
                INSERT INTO orders (id, reservation_id, status)
                VALUES (%s, %s, 'CHECKOUT_PENDING')
                """,
                (order_id, request.reservation_id),
            )
            conn.execute(
                "UPDATE reservations SET status = 'CHECKOUT_PENDING' WHERE id = %s",
                (request.reservation_id,),
            )
            body = {"order_id": str(order_id), "status": "CHECKOUT_PENDING"}
            _complete_idempotency(conn, idempotency_key, 201, body)
            return body
    except HTTPException:
        raise
    except psycopg.Error as error:
        logger.exception("Checkout creation failed")
        raise HTTPException(500, detail={"code": "DATABASE_ERROR"}) from error


@app.get("/orders/{order_id}")
def get_order(order_id: uuid.UUID):
    with connection() as conn:
        order = conn.execute(
            """
            SELECT o.id, o.status, o.created_at, o.updated_at, o.reservation_id,
                   r.status AS reservation_status
            FROM orders o JOIN reservations r ON r.id = o.reservation_id
            WHERE o.id = %s
            """,
            (order_id,),
        ).fetchone()
        if order is None:
            raise HTTPException(404, detail={"code": "ORDER_NOT_FOUND"})
        lines = conn.execute(
            """
            SELECT sku, node_id, quantity FROM order_fulfilment
            WHERE order_id = %s ORDER BY sku, node_id
            """,
            (order["id"],),
        ).fetchall()
    return {
        "order_id": str(order["id"]),
        "status": order["status"],
        "reservation_status": order["reservation_status"],
        "fulfilment": [dict(line) for line in lines],
        "created_at": order["created_at"],
        "updated_at": order["updated_at"],
    }


@app.get("/inventory")
def inventory_positions():
    with connection() as conn:
        rows = conn.execute(
            "SELECT * FROM inventory_positions ORDER BY sku, node_id"
        ).fetchall()
    return [dict(row) for row in rows]
