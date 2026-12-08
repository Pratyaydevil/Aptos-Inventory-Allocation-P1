import time
import uuid

import httpx
import pytest


pytestmark = [pytest.mark.integration, pytest.mark.slow]


def test_expired_hold_is_released_without_a_mutating_api_call(
    api_replicas, seed_inventory, inventory_position
):
    api1, api2 = api_replicas
    suffix = uuid.uuid4().hex
    sku = f"API-EXPIRY-{suffix}"
    node = f"API-EXPIRY-NODE-{suffix}"

    seeded = seed_inventory(
        api1,
        [{"node_id": node, "distance_km": 1}],
        [{"sku": sku, "node_id": node, "quantity": 10}],
    )
    assert seeded.status_code == 201, seeded.text

    reservation = httpx.post(
        f"{api1}/reservations",
        headers={"Idempotency-Key": f"api-expiry-{suffix}"},
        json={"lines": [{"sku": sku, "quantity": 3}]},
        timeout=10,
    )
    assert reservation.status_code == 201, reservation.text
    assert reservation.json()["expires_in_seconds"] == 300
    reservation_id = reservation.json()["reservation_id"]

    held = inventory_position(api2, sku, node)
    assert held["reserved_qty"] == 3
    assert held["online_available"] == 7

    deadline = time.monotonic() + 330
    while time.monotonic() < deadline:
        time.sleep(5)
        position = inventory_position(api2, sku, node)
        if position["reserved_qty"] == 0:
            break
    else:
        pytest.fail("The background worker did not expire the five-minute hold")

    assert position["sold_qty"] == 0
    assert position["physical_available"] == 10
    assert position["online_available"] == 10

    checkout = httpx.post(
        f"{api1}/checkout",
        headers={"Idempotency-Key": f"checkout-expired-{suffix}"},
        json={"reservation_id": reservation_id},
        timeout=10,
    )
    assert checkout.status_code == 409
    assert checkout.json() == {"detail": {"code": "RESERVATION_NOT_ACTIVE"}}
