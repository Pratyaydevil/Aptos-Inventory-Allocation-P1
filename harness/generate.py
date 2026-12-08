"""Seed a repeatable, varied inventory dataset through the public API."""

import argparse
import hashlib
import random

import httpx


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:8001")
    parser.add_argument("--skus", type=int, default=50)
    parser.add_argument("--nodes", type=int, default=15)
    parser.add_argument("--warehouses", type=int)
    parser.add_argument("--stores", type=int)
    parser.add_argument("--stock-units", type=int, default=1200)
    parser.add_argument("--seed", type=int, default=73)
    parser.add_argument("--sku-prefix", default="SKU-")
    parser.add_argument("--node-prefix", default="")
    args = parser.parse_args()
    if args.warehouses is not None or args.stores is not None:
        warehouses = args.warehouses or 0
        stores = args.stores or 0
        if warehouses < 0 or stores < 0 or warehouses + stores == 0:
            parser.error("warehouse/store counts must be nonnegative and total > 0")
        node_ids = [
            *(f"{args.node_prefix}WH-{index + 1:03}" for index in range(warehouses)),
            *(f"{args.node_prefix}STORE-{index + 1:03}" for index in range(stores)),
        ]
    else:
        if args.nodes <= 0:
            parser.error("--nodes must be positive")
        node_ids = [f"{args.node_prefix}N{index:02}" for index in range(args.nodes)]
    if args.skus <= 0 or args.stock_units < 0:
        parser.error("--skus must be positive and --stock-units nonnegative")
    if not args.sku_prefix or len(args.sku_prefix) + 3 > 80:
        parser.error("--sku-prefix must be nonempty and leave room for the SKU index")
    if len(args.node_prefix) + 9 > 80:
        parser.error("--node-prefix must leave room for the longest node ID")
    random.seed(args.seed)

    nodes = [
        {"node_id": node_id, "distance_km": round(random.uniform(1, 150), 2)}
        for node_id in node_ids
    ]
    stock_counts = {
        (f"{args.sku_prefix}{sku_index:03}", node["node_id"]): 0
        for sku_index in range(args.skus)
        for node in nodes
    }
    positions = list(stock_counts)
    for _ in range(args.stock_units):
        stock_counts[random.choice(positions)] += 1

    stock = []
    for sku_index in range(args.skus):
        sku = f"{args.sku_prefix}{sku_index:03}"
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
        headers={
            "Idempotency-Key": "seed-"
            + hashlib.sha256(
                "\0".join(
                    [
                        str(args.seed),
                        str(args.skus),
                        str(args.stock_units),
                        args.sku_prefix,
                        args.node_prefix,
                        *node_ids,
                    ]
                ).encode("utf-8")
            ).hexdigest()
        },
        json={"nodes": nodes, "stock": stock},
        timeout=30,
    )
    response.raise_for_status()
    result = response.json()
    expected = {"nodes": len(nodes), "stock_rows": len(stock)}
    if result != expected:
        raise RuntimeError(
            "Inventory API returned a different dataset result; "
            f"expected {expected}, received {result}"
        )
    print(
        f"Seeded {len(nodes)} nodes and {len(stock)} SKU/node positions; "
        f"{args.stock_units} total units across {args.skus} SKUs."
    )


if __name__ == "__main__":
    main()
