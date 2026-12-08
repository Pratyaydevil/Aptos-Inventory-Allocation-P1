"""Check stock conservation and safety-stock invariants through the API."""

import argparse

import httpx


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:8001")
    args = parser.parse_args()
    response = httpx.get(f"{args.url}/inventory", timeout=30)
    response.raise_for_status()
    rows = response.json()
    failures = []
    for row in rows:
        if row["sold_qty"] + row["reserved_qty"] + row["physical_available"] != row["initial_qty"]:
            failures.append(f"conservation failed: {row['sku']} @ {row['node_id']}")
        if row["physical_available"] < row["safety_stock"]:
            failures.append(f"safety stock breached: {row['sku']} @ {row['node_id']}")
        if row["reserved_qty"] < 0 or row["sold_qty"] < 0:
            failures.append(f"negative stock counter: {row['sku']} @ {row['node_id']}")
    if failures:
        raise SystemExit("\n".join(failures))
    print(f"PASS: {len(rows)} SKU/node positions conserve stock and preserve safety stock")


if __name__ == "__main__":
    main()
