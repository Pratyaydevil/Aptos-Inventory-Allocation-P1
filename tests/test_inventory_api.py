import uuid

import httpx
import pytest


pytestmark = pytest.mark.integration


def test_safety_stock_reservation_counters_and_replays(
    api_replicas, seed_inventory, inventory_position
):
    api1, api2 = api_replicas
    suffix = uuid.uuid4().hex
    sku = f"API-SAFETY-{suffix}"
    store = f"API-STORE-{suffix}"
    warehouse = f"API-WH-{suffix}"

    seeded = seed_inventory(
        api1,
        [
            {"node_id": store, "distance_km": 1},
            {"node_id": warehouse, "distance_km": 10},
        ],
        [
            {"sku": sku, "node_id": store, "quantity": 3, "safety_stock": 2},
            {"sku": sku, "node_id": warehouse, "quantity": 2, "safety_stock": 0},
        ],
    )
    assert seeded.status_code == 201, seeded.text

    store_position = inventory_position(api2, sku, store)
    assert store_position["physical_available"] == 3
    assert store_position["online_available"] == 1
    assert store_position["safety_stock"] == 2

    body = {"lines": [{"sku": sku, "quantity": 2}]}
    key = f"api-reservation-{suffix}"
    first = httpx.post(
        f"{api1}/reservations",
        headers={"Idempotency-Key": key},
        json=body,
        timeout=10,
    )
    assert first.status_code == 201, first.text
    assert first.json()["expires_in_seconds"] == 300
    assert first.json()["hold_placement"] == {sku: {warehouse: 2}}

    replay = httpx.post(
        f"{api2}/reservations",
        headers={"Idempotency-Key": key},
        json=body,
        timeout=10,
    )
    assert replay.status_code == first.status_code
    assert replay.json() == first.json()

    warehouse_position = inventory_position(api2, sku, warehouse)
    assert warehouse_position["reserved_qty"] == 2
    assert warehouse_position["sold_qty"] == 0
    assert warehouse_position["online_available"] == 0

    insufficient = httpx.post(
        f"{api2}/reservations",
        headers={"Idempotency-Key": f"api-out-of-stock-{suffix}"},
        json=body,
        timeout=10,
    )
    assert insufficient.status_code == 409
    assert insufficient.json() == {"detail": {"code": "OUT_OF_STOCK"}}

    reused = httpx.post(
        f"{api2}/checkout",
        headers={"Idempotency-Key": key},
        json={"reservation_id": first.json()["reservation_id"]},
        timeout=10,
    )
    assert reused.status_code == 409
    assert reused.json() == {"detail": {"code": "IDEMPOTENCY_KEY_REUSED"}}


def test_api_allocator_minimizes_shipments_then_distance(
    api_replicas, seed_inventory
):
    api1, _ = api_replicas
    suffix = uuid.uuid4().hex
    node_w1 = f"API-W1-{suffix}"
    node_s7 = f"API-S7-{suffix}"
    node_w2 = f"API-W2-{suffix}"
    sku_a, sku_b, sku_c = (
        f"API-A-{suffix}",
        f"API-B-{suffix}",
        f"API-C-{suffix}",
    )
    seeded = seed_inventory(
        api1,
        [
            {"node_id": node_w1, "distance_km": 10},
            {"node_id": node_s7, "distance_km": 5},
            {"node_id": node_w2, "distance_km": 40},
        ],
        [
            {"sku": sku_a, "node_id": node_w1, "quantity": 1},
            {"sku": sku_a, "node_id": node_w2, "quantity": 1},
            {"sku": sku_b, "node_id": node_w1, "quantity": 1},
            {"sku": sku_b, "node_id": node_w2, "quantity": 1},
            {"sku": sku_c, "node_id": node_s7, "quantity": 1},
            {"sku": sku_c, "node_id": node_w2, "quantity": 1},
        ],
    )
    assert seeded.status_code == 201, seeded.text

    response = httpx.post(
        f"{api1}/reservations",
        headers={"Idempotency-Key": f"api-allocation-{suffix}"},
        json={
            "lines": [
                {"sku": sku_a, "quantity": 1},
                {"sku": sku_b, "quantity": 1},
                {"sku": sku_c, "quantity": 1},
            ]
        },
        timeout=10,
    )
    assert response.status_code == 201, response.text
    result = response.json()
    assert result["shipments"] == 1
    assert result["total_distance_km"] == 40
    assert result["hold_placement"] == {
        sku_a: {node_w2: 1},
        sku_b: {node_w2: 1},
        sku_c: {node_w2: 1},
    }


def test_api_allocator_prefers_shorter_distance_when_shipments_tie(
    api_replicas, seed_inventory
):
    api1, _ = api_replicas
    suffix = uuid.uuid4().hex
    sku = f"API-DISTANCE-{suffix}"
    near_node = f"API-NEAR-{suffix}"
    far_node = f"API-FAR-{suffix}"
    seeded = seed_inventory(
        api1,
        [
            {"node_id": near_node, "distance_km": 5},
            {"node_id": far_node, "distance_km": 40},
        ],
        [
            {"sku": sku, "node_id": near_node, "quantity": 1},
            {"sku": sku, "node_id": far_node, "quantity": 1},
        ],
    )
    assert seeded.status_code == 201, seeded.text

    response = httpx.post(
        f"{api1}/reservations",
        headers={"Idempotency-Key": f"api-distance-{suffix}"},
        json={"lines": [{"sku": sku, "quantity": 1}]},
        timeout=10,
    )
    assert response.status_code == 201, response.text
    assert response.json()["shipments"] == 1
    assert response.json()["total_distance_km"] == 5
    assert response.json()["hold_placement"] == {sku: {near_node: 1}}


def test_api_rejects_reservation_without_idempotency_key(api_replicas):
    api1, _ = api_replicas
    response = httpx.post(
        f"{api1}/reservations",
        json={"lines": [{"sku": "missing-key", "quantity": 1}]},
        timeout=10,
    )
    assert response.status_code == 422
