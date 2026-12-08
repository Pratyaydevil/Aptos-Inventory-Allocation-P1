"""Concurrent checkout driver; the database invariant checker is run separately."""

import argparse
import concurrent.futures
import time
import uuid

import httpx


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:8001")
    parser.add_argument("--url2", default="http://localhost:8002")
    parser.add_argument("--requests", type=int, default=5000)
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--skus", type=int, default=50)
    parser.add_argument("--wait-seconds", type=int, default=360)
    args = parser.parse_args()

    def checkout(index: int) -> str:
        key = f"load-{uuid.uuid4()}"
        sku = f"SKU-{index % args.skus:03}"
        url = args.url if index % 2 == 0 else args.url2
        with httpx.Client(timeout=30) as client:
            reservation = client.post(
                f"{url}/reservations",
                headers={"Idempotency-Key": f"r-{key}"},
                json={"lines": [{"sku": sku, "quantity": 1}]},
            )
            if reservation.status_code == 409:
                return "OUT_OF_STOCK"
            reservation.raise_for_status()
            result = client.post(
                f"{url}/checkout",
                headers={"Idempotency-Key": f"c-{key}"},
                json={"reservation_id": reservation.json()["reservation_id"]},
            )
            result.raise_for_status()
            return result.json()["order_id"]

    counts = {"OUT_OF_STOCK": 0, "ACCEPTED": 0}
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as executor:
        for result in executor.map(checkout, range(args.requests)):
            counts["OUT_OF_STOCK" if result == "OUT_OF_STOCK" else "ACCEPTED"] += 1
    print(counts)
    if counts["ACCEPTED"] == 0:
        raise SystemExit("FAIL: no reservation was accepted; seed inventory before load")

    deadline = time.monotonic() + args.wait_seconds
    while time.monotonic() < deadline:
        inventory_response = httpx.get(f"{args.url}/inventory", timeout=30)
        inventory_response.raise_for_status()
        rows = inventory_response.json()
        if not rows:
            raise SystemExit("FAIL: inventory is empty; seed inventory before load")
        if all(row["reserved_qty"] == 0 for row in rows):
            print("PASS: no reserved stock remains after checkout processing")
            return
        time.sleep(1)
    raise SystemExit("FAIL: reservations remain after the configured recovery window")


if __name__ == "__main__":
    main()
