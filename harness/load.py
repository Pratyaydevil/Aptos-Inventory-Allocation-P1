"""Concurrent checkout driver with optional replica-kill and replay checks."""

import argparse
import concurrent.futures
import os
import subprocess
import time
import uuid

import httpx
import psycopg


def dsn() -> str:
    return os.environ.get(
        "DATABASE_URL",
        "postgresql://aptos:aptos@localhost:5432/inventory",
    )


def _post_with_failover(
    urls: tuple[str, str], path: str, key: str, body: dict
) -> tuple[httpx.Response, str]:
    last_error = None
    with httpx.Client(timeout=30) as client:
        for attempt in range(6):
            url = urls[attempt % len(urls)]
            try:
                return (
                    client.post(
                        f"{url}{path}",
                        headers={"Idempotency-Key": key},
                        json=body,
                    ),
                    url,
                )
            except httpx.RequestError as error:
                last_error = error
                time.sleep(0.1 * (attempt + 1))
    raise RuntimeError(f"request failed on both replicas: {last_error}") from last_error


def _order_count() -> int:
    try:
        with psycopg.connect(dsn()) as conn:
            return conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    except psycopg.OperationalError:
        if os.environ.get("DATABASE_URL"):
            raise
        print("Host database connection unavailable; querying the Compose db service.")
        result = subprocess.run(
            [
                "docker",
                "compose",
                "exec",
                "-T",
                "db",
                "psql",
                "-U",
                "aptos",
                "-d",
                "inventory",
                "-Atqc",
                "SELECT COUNT(*) FROM orders",
            ],
            check=True,
            capture_output=True,
            text=True,
        )
        try:
            return int(result.stdout.strip())
        except ValueError as error:
            raise RuntimeError("Compose psql returned an invalid order count") from error


def _kill_and_restart(service: str, url: str) -> None:
    subprocess.run(
        ["docker", "compose", "kill", "--signal", "KILL", service],
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["docker", "compose", "up", "-d", service],
        check=True,
        capture_output=True,
        text=True,
    )
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            response = httpx.get(f"{url}/health", timeout=3)
            if response.status_code == 200:
                response.raise_for_status()
                print(f"PASS: {service} recovered after SIGKILL")
                return
        except httpx.RequestError:
            pass
        time.sleep(1)
    raise RuntimeError(f"{service} did not become healthy after restart")


def _replay_and_check(samples: list[dict], count: int, urls: tuple[str, str]) -> None:
    if count == 0:
        return
    if len(samples) < count:
        raise SystemExit(
            f"FAIL: only {len(samples)} successful checkouts available for "
            f"{count} requested idempotency replays"
        )

    before = _order_count()

    for sample in samples[:count]:
        replay_url = urls[1] if sample["url"] == urls[0] else urls[0]
        response, _ = _post_with_failover(
            (replay_url, sample["url"]),
            "/checkout",
            sample["key"],
            {"reservation_id": sample["reservation_id"]},
        )
        response.raise_for_status()
        if (
            response.status_code != sample["status_code"]
            or response.json() != sample["body"]
        ):
            raise SystemExit(
                f"FAIL: idempotency replay changed response for {sample['key']}"
            )

    after = _order_count()
    if after != before:
        raise SystemExit(
            f"FAIL: replay created {after - before} additional order(s)"
        )
    print(f"PASS: {count} checkout replays were identical and created no orders")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:8001")
    parser.add_argument("--url2", default="http://localhost:8002")
    parser.add_argument("--requests", type=int, default=5000)
    parser.add_argument("--workers", type=int, default=32)
    parser.add_argument("--skus", type=int, default=50)
    parser.add_argument("--sku-prefix", default="SKU-")
    parser.add_argument("--wait-seconds", type=int, default=360)
    parser.add_argument("--replay-count", type=int, default=500)
    parser.add_argument("--kill-replica", choices=("api1", "api2"))
    parser.add_argument("--kill-after", type=int)
    args = parser.parse_args()
    if args.requests <= 0 or args.workers <= 0 or args.skus <= 0:
        parser.error("--requests, --workers, and --skus must be positive")
    if args.wait_seconds < 0 or args.replay_count < 0:
        parser.error("--wait-seconds and --replay-count must be nonnegative")
    kill_after = (
        args.kill_after
        if args.kill_after is not None
        else args.requests // 2
    )
    if args.kill_replica and not 0 < kill_after < args.requests:
        parser.error("--kill-after must be between zero and --requests")

    urls = (args.url.rstrip("/"), args.url2.rstrip("/"))

    def checkout(index: int) -> dict:
        key = f"load-{uuid.uuid4()}"
        sku = f"{args.sku_prefix}{index % args.skus:03}"
        preferred_url = urls[index % len(urls)]
        reservation_response, reservation_url = _post_with_failover(
            (preferred_url, urls[1] if preferred_url == urls[0] else urls[0]),
            "/reservations",
            f"r-{key}",
            {"lines": [{"sku": sku, "quantity": 1}]},
        )
        if reservation_response.status_code == 409:
            if reservation_response.json().get("detail", {}).get("code") != "OUT_OF_STOCK":
                raise RuntimeError(
                    "reservation returned an unexpected conflict: "
                    f"{reservation_response.text}"
                )
            return {"accepted": False}
        reservation_response.raise_for_status()
        reservation_id = reservation_response.json()["reservation_id"]

        checkout_response, checkout_url = _post_with_failover(
            (reservation_url, urls[1] if reservation_url == urls[0] else urls[0]),
            "/checkout",
            f"c-{key}",
            {"reservation_id": reservation_id},
        )
        checkout_response.raise_for_status()
        return {
            "accepted": True,
            "key": f"c-{key}",
            "reservation_id": reservation_id,
            "order_id": checkout_response.json()["order_id"],
            "status_code": checkout_response.status_code,
            "body": checkout_response.json(),
            "url": checkout_url,
        }

    counts = {"OUT_OF_STOCK": 0, "ACCEPTED": 0}
    replay_samples = []
    killed = False
    completed = 0
    progress_interval = max(1, min(500, args.requests // 20))
    if args.kill_replica:
        survivor_url = urls[1] if args.kill_replica == "api1" else urls[0]
        killed_url = urls[0] if args.kill_replica == "api1" else urls[1]
    else:
        survivor_url = urls[0]
        killed_url = ""

    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as executor:
        futures = [executor.submit(checkout, index) for index in range(args.requests)]
        for future in concurrent.futures.as_completed(futures):
            result = future.result()
            completed += 1
            if result["accepted"]:
                counts["ACCEPTED"] += 1
                if len(replay_samples) < args.replay_count:
                    replay_samples.append(result)
            else:
                counts["OUT_OF_STOCK"] += 1

            if completed % progress_interval == 0 or completed == args.requests:
                print(
                    f"Progress: {completed}/{args.requests} attempts "
                    f"(accepted={counts['ACCEPTED']}, "
                    f"out_of_stock={counts['OUT_OF_STOCK']})",
                    flush=True,
                )

            if (
                args.kill_replica
                and not killed
                and completed >= kill_after
            ):
                print(
                    f"Killing {args.kill_replica} after {completed} completed "
                    f"checkout attempts",
                    flush=True,
                )
                _kill_and_restart(args.kill_replica, killed_url)
                killed = True

    print(counts, flush=True)
    if counts["ACCEPTED"] == 0:
        raise SystemExit("FAIL: no reservation was accepted; seed inventory before load")
    if args.kill_replica and not killed:
        raise SystemExit("FAIL: replica-kill point was not reached")

    _replay_and_check(replay_samples, args.replay_count, urls)

    deadline = time.monotonic() + args.wait_seconds
    while time.monotonic() < deadline:
        inventory_response = httpx.get(f"{survivor_url}/inventory", timeout=30)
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
