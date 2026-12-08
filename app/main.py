from __future__ import annotations

import asyncio
import logging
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
                for statement in statements:
                    conn.execute(statement)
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
                cursor = conn.execute(
                    """
                    INSERT INTO inventory (sku, node_id, initial_qty, safety_stock)
                    VALUES (%s, %s, %s, %s)
                    ON CONFLICT (sku, node_id) DO UPDATE
                    SET initial_qty = EXCLUDED.initial_qty,
                        safety_stock = EXCLUDED.safety_stock
                    WHERE inventory.sold_qty = 0 AND inventory.reserved_qty = 0
                    """,
                    (item.sku, item.node_id, item.quantity, item.safety_stock),
                )
                if cursor.rowcount == 0:
                    body = {"detail": {"code": "INVENTORY_ALREADY_IN_USE"}}
                    _complete_idempotency(conn, idempotency_key, 409, body)
                    response.status_code = 409
                    return body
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
        with connection() as conn:
            replay = _idempotency_result(conn, idempotency_key, "reservation")
            if replay:
                response.status_code = replay[0]
                return replay[1]
            rows = conn.execute(
                """
                SELECT i.sku, i.node_id,
                       i.initial_qty - i.sold_qty - i.reserved_qty - i.safety_stock AS capacity,
                       n.distance_km
                FROM inventory i JOIN nodes n ON n.id = i.node_id
                WHERE i.sku = ANY(%s)
                ORDER BY i.sku, i.node_id
                FOR UPDATE OF i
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
            conn.execute(
                """
                INSERT INTO reservations (id, status, expires_at)
                VALUES (%s, 'HELD', now() + interval '5 minutes')
                """,
                (reservation_id,),
            )
            for sku, node_quantities in allocation.quantities.items():
                for node_id, quantity in node_quantities.items():
                    conn.execute(
                        """
                        UPDATE inventory SET reserved_qty = reserved_qty + %s
                        WHERE sku = %s AND node_id = %s
                        """,
                        (quantity, sku, node_id),
                    )
                    conn.execute(
                        """
                        INSERT INTO reservation_lines (reservation_id, sku, node_id, quantity)
                        VALUES (%s, %s, %s, %s)
                        """,
                        (reservation_id, sku, node_id, quantity),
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
    except HTTPException:
        raise
    except psycopg.Error as error:
        logger.exception("Reservation creation failed")
        raise HTTPException(500, detail={"code": "DATABASE_ERROR"}) from error


@app.post("/checkout", status_code=202)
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
            _complete_idempotency(conn, idempotency_key, 202, body)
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
