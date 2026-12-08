import uuid

import httpx
import pytest


pytestmark = pytest.mark.integration


def test_reservation_explanation_reports_persisted_node_rationale(
    api_replicas, seed_inventory
):
    api1, _ = api_replicas
    suffix = uuid.uuid4().hex
    sku = f"API-EXPLAIN-{suffix}"
    node = f"API-EXPLAIN-NODE-{suffix}"

    seeded = seed_inventory(
        api1,
        [{"node_id": node, "distance_km": 7}],
        [{"sku": sku, "node_id": node, "quantity": 4}],
    )
    assert seeded.status_code == 201, seeded.text

    reservation = httpx.post(
        f"{api1}/reservations",
        headers={"Idempotency-Key": f"explain-{suffix}"},
        json={"lines": [{"sku": sku, "quantity": 2}]},
        timeout=10,
    )
    assert reservation.status_code == 201, reservation.text
    reservation_id = reservation.json()["reservation_id"]

    explanation = httpx.get(
        f"{api1}/reservations/{reservation_id}/explanation",
        timeout=10,
    )
    assert explanation.status_code == 200, explanation.text
    body = explanation.json()
    assert body["reservation_id"] == reservation_id
    assert body["reservation_status"] == "HELD"
    assert body["explanation"]["shipments"] == 1
    assert body["explanation"]["total_distance_km"] == 7
    assert body["explanation"]["selected_nodes"][0]["node_id"] == node
    assert body["explanation"]["selected_nodes"][0]["lines"] == [
        {
            "sku": sku,
            "quantity": 2,
            "online_capacity_at_reservation": 4,
        }
    ]


def test_reservation_explanation_returns_404_for_missing_reservation(api_replicas):
    api1, _ = api_replicas
    response = httpx.get(
        f"{api1}/reservations/{uuid.uuid4()}/explanation",
        timeout=10,
    )
    assert response.status_code == 404
    assert response.json() == {"detail": {"code": "RESERVATION_NOT_FOUND"}}
