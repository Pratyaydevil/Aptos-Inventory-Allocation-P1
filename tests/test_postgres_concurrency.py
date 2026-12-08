import os
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient

from app.db import dsn
from app.main import app


@pytest.mark.integration
def test_last_unit_race_and_idempotent_replays():
    if not os.environ.get("DATABASE_URL"):
        pytest.skip("Set DATABASE_URL to run PostgreSQL integration tests")
    try:
        with psycopg.connect(dsn()) as conn:
            conn.execute("SELECT 1")
    except psycopg.OperationalError as error:
        pytest.skip(f"PostgreSQL is unavailable: {error}")

    suffix = uuid.uuid4().hex
    sku = f"RACE-{suffix}"
    node = f"NODE-{suffix}"
    with TestClient(app) as client:
        seeded = client.post(
            "/inventory",
            headers={"Idempotency-Key": f"seed-{suffix}"},
            json={
                "nodes": [{"node_id": node, "distance_km": 1}],
                "stock": [{"sku": sku, "node_id": node, "quantity": 1}],
            },
        )
        assert seeded.status_code == 201

        def reserve(index):
            return client.post(
                "/reservations",
                headers={"Idempotency-Key": f"race-{suffix}-{index}"},
                json={"lines": [{"sku": sku, "quantity": 1}]},
            )

        with ThreadPoolExecutor(max_workers=16) as executor:
            responses = list(executor.map(reserve, range(16)))

        successes = [result for result in responses if result.status_code == 201]
        failures = [result for result in responses if result.status_code == 409]
        assert len(successes) == 1
        assert len(failures) == 15
        assert reserve(0).status_code == responses[0].status_code
        assert reserve(0).json() == responses[0].json()

        row = client.get("/inventory").json()
        position = next(item for item in row if item["sku"] == sku)
        assert position["reserved_qty"] == 1
        assert position["sold_qty"] == 0
        assert position["physical_available"] == 0


@pytest.mark.integration
def test_in_flight_idempotency_replay_returns_one_reservation(api_replicas):
    api1, api2 = api_replicas
    suffix = uuid.uuid4().hex
    sku = f"IDEMPOTENT-{suffix}"
    node = f"IDEMPOTENT-NODE-{suffix}"
    key = f"in-flight-{suffix}"
    worker_count = 8
    start = threading.Barrier(worker_count)

    seeded = httpx.post(
        f"{api1}/inventory",
        headers={"Idempotency-Key": f"seed-{suffix}"},
        json={
            "nodes": [{"node_id": node, "distance_km": 1}],
            "stock": [{"sku": sku, "node_id": node, "quantity": 10}],
        },
        timeout=10,
    )
    assert seeded.status_code == 201, seeded.text

    def reserve(index):
        start.wait(timeout=5)
        return httpx.post(
            (api1, api2)[index % 2] + "/reservations",
            headers={"Idempotency-Key": key},
            json={"lines": [{"sku": sku, "quantity": 1}]},
            timeout=10,
        )

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        responses = list(executor.map(reserve, range(worker_count)))

    assert all(response.status_code == 201 for response in responses)
    assert len({response.json()["reservation_id"] for response in responses}) == 1
    inventory = httpx.get(f"{api2}/inventory", timeout=10)
    inventory.raise_for_status()
    position = next(row for row in inventory.json() if row["sku"] == sku)
    assert position["reserved_qty"] == 1


@pytest.mark.integration
def test_last_unit_race_across_two_replicas():
    if not os.environ.get("DATABASE_URL"):
        pytest.skip("Set DATABASE_URL to run PostgreSQL integration tests")

    replicas = ("http://localhost:8001", "http://localhost:8002")
    suffix = uuid.uuid4().hex
    sku = f"REPLICA-RACE-{suffix}"
    node = f"REPLICA-NODE-{suffix}"

    seeded = httpx.post(
        f"{replicas[0]}/inventory",
        headers={"Idempotency-Key": f"replica-seed-{suffix}"},
        json={
            "nodes": [{"node_id": node, "distance_km": 1}],
            "stock": [{"sku": sku, "node_id": node, "quantity": 1}],
        },
        timeout=10,
    )
    assert seeded.status_code == 201, seeded.text

    start = threading.Barrier(2)

    def reserve(replica: str, customer: int) -> httpx.Response:
        start.wait(timeout=5)
        return httpx.post(
            f"{replica}/reservations",
            headers={"Idempotency-Key": f"replica-race-{suffix}-{customer}"},
            json={"lines": [{"sku": sku, "quantity": 1}]},
            timeout=10,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(reserve, replicas, range(2)))

    assert sorted(result.status_code for result in results) == [201, 409]
    rejected = next(result for result in results if result.status_code == 409)
    assert rejected.json() == {"detail": {"code": "OUT_OF_STOCK"}}

    inventory = httpx.get(f"{replicas[1]}/inventory", timeout=10)
    inventory.raise_for_status()
    position = next(row for row in inventory.json() if row["sku"] == sku)
    assert position["reserved_qty"] == 1
    assert position["sold_qty"] == 0
    assert position["physical_available"] == 0


@pytest.mark.integration
def test_hot_sku_reservations_use_multiple_shards_without_overselling():
    if not os.environ.get("DATABASE_URL"):
        pytest.skip("Set DATABASE_URL to run PostgreSQL integration tests")

    replicas = ("http://localhost:8001", "http://localhost:8002")
    suffix = uuid.uuid4().hex
    sku = f"HOT-SKU-{suffix}"
    node = f"HOT-NODE-{suffix}"
    request_count = 64

    seeded = httpx.post(
        f"{replicas[0]}/inventory",
        headers={"Idempotency-Key": f"hot-seed-{suffix}"},
        json={
            "nodes": [{"node_id": node, "distance_km": 1}],
            "stock": [{"sku": sku, "node_id": node, "quantity": 200}],
        },
        timeout=10,
    )
    assert seeded.status_code == 201, seeded.text

    def reserve(index):
        return httpx.post(
            f"{replicas[index % 2]}/reservations",
            headers={"Idempotency-Key": f"hot-reserve-{suffix}-{index}"},
            json={"lines": [{"sku": sku, "quantity": 1}]},
            timeout=30,
        )

    with ThreadPoolExecutor(max_workers=32) as executor:
        responses = list(executor.map(reserve, range(request_count)))

    assert all(response.status_code == 201 for response in responses), [
        response.text for response in responses if response.status_code != 201
    ]

    inventory = httpx.get(f"{replicas[1]}/inventory", timeout=10)
    inventory.raise_for_status()
    position = next(row for row in inventory.json() if row["sku"] == sku)
    assert position["reserved_qty"] == request_count
    assert position["sold_qty"] == 0
    assert position["physical_available"] == 200 - request_count

    try:
        with psycopg.connect(dsn()) as conn:
            shard_rows = conn.execute(
                """
                SELECT shard_id, reserved_qty
                FROM inventory_shards
                WHERE sku = %s AND node_id = %s
                """,
                (sku, node),
            ).fetchall()
    except psycopg.OperationalError as error:
        pytest.skip(f"Host cannot connect to PostgreSQL for shard inspection: {error}")
    active_shards = [row for row in shard_rows if row[1] > 0]
    assert len(active_shards) > 1
    assert sum(row[1] for row in shard_rows) == request_count
