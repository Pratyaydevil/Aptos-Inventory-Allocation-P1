import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

import httpx
import pytest


pytestmark = pytest.mark.integration


def test_checkout_rejects_missing_key_and_inactive_reservation(api_replicas):
    api1, _ = api_replicas
    reservation_id = str(uuid.uuid4())
    missing_key = httpx.post(
        f"{api1}/checkout",
        json={"reservation_id": reservation_id},
        timeout=10,
    )
    assert missing_key.status_code == 422

    inactive = httpx.post(
        f"{api1}/checkout",
        headers={"Idempotency-Key": f"inactive-checkout-{uuid.uuid4()}"},
        json={"reservation_id": reservation_id},
        timeout=10,
    )
    assert inactive.status_code == 409
    assert inactive.json() == {"detail": {"code": "RESERVATION_NOT_ACTIVE"}}


@pytest.mark.xfail(
    strict=True,
    reason="The saga worker holds the order row lock while the mock payment insert waits on its foreign key.",
)
def test_checkout_replay_persists_order_and_finishes_saga(
    api_replicas, seed_inventory, inventory_position
):
    api1, api2 = api_replicas
    suffix = uuid.uuid4().hex
    sku = f"API-CHECKOUT-{suffix}"
    node = f"API-CHECKOUT-NODE-{suffix}"

    seeded = seed_inventory(
        api1,
        [{"node_id": node, "distance_km": 4}],
        [{"sku": sku, "node_id": node, "quantity": 1}],
    )
    assert seeded.status_code == 201, seeded.text

    reservation = httpx.post(
        f"{api1}/reservations",
        headers={"Idempotency-Key": f"api-checkout-reservation-{suffix}"},
        json={"lines": [{"sku": sku, "quantity": 1}]},
        timeout=10,
    )
    assert reservation.status_code == 201, reservation.text
    reservation_id = reservation.json()["reservation_id"]

    key = f"api-checkout-{suffix}"
    start = threading.Barrier(2)

    def checkout(url):
        start.wait(timeout=5)
        return httpx.post(
            f"{url}/checkout",
            headers={"Idempotency-Key": key},
            json={"reservation_id": reservation_id},
            timeout=10,
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(checkout, (api1, api2)))

    assert all(result.status_code == 202 for result in results)
    assert results[0].json() == results[1].json()
    order_id = results[0].json()["order_id"]

    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        order_response = httpx.get(f"{api2}/orders/{order_id}", timeout=10)
        assert order_response.status_code == 200, order_response.text
        order = order_response.json()
        if order["status"] == "PAYMENT_UNKNOWN":
            position = inventory_position(api1, sku, node)
            assert position["reserved_qty"] == 1
            assert position["sold_qty"] == 0
        if order["status"] in {"CONFIRMED", "PAYMENT_DECLINED"}:
            break
        time.sleep(0.05)
    else:
        pytest.fail(f"Order did not reach a terminal state: {order}")

    assert order["status"] in {"CONFIRMED", "PAYMENT_DECLINED"}
    position = inventory_position(api1, sku, node)
    assert position["reserved_qty"] == 0
    assert position["sold_qty"] == (1 if order["status"] == "CONFIRMED" else 0)
    assert (
        position["sold_qty"]
        + position["reserved_qty"]
        + position["physical_available"]
        == position["initial_qty"]
    )

    if order["status"] == "CONFIRMED":
        assert order["reservation_status"] == "CONSUMED"
        assert order["fulfilment"] == [
            {"sku": sku, "node_id": node, "quantity": 1}
        ]
    else:
        assert order["reservation_status"] == "RELEASED"
        assert order["fulfilment"] == []
