"""Seed a repeatable, varied inventory dataset through the public API."""

import argparse
import random

import httpx


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:8001")
    parser.add_argument("--skus", type=int, default=50)
    parser.add_argument("--nodes", type=int, default=15)
    parser.add_argument("--stock-units", type=int, default=1200)
    parser.add_argument("--seed", type=int, default=73)
    args = parser.parse_args()
    random.seed(args.seed)

    nodes = [
        {"node_id": f"N{index:02}", "distance_km": round(random.uniform(1, 150), 2)}
        for index in range(args.nodes)
    ]
    stock_counts = {
        (f"SKU-{sku_index:03}", node["node_id"]): 0
        for sku_index in range(args.skus)
        for node in nodes
    }
    positions = list(stock_counts)
    for _ in range(args.stock_units):
        stock_counts[random.choice(positions)] += 1

    stock = []
    for sku_index in range(args.skus):
        sku = f"SKU-{sku_index:03}"
        for node in nodes:
            quantity = stock_counts[(sku, node["node_id"])]
            safety = min(quantity, random.randint(0, 2))
            stock.append(
                {
                    "sku": sku,
                    "node_id": node["node_id"],
                    "quantity": quantity,
                    "safety_stock": safety,
                }
            )
    response = httpx.post(
        f"{args.url}/inventory",
        headers={"Idempotency-Key": f"seed-{args.seed}"},
        json={"nodes": nodes, "stock": stock},
        timeout=30,
    )
    response.raise_for_status()
    print(response.json())


if __name__ == "__main__":
    main()
