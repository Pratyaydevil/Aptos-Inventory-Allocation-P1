"""Compare bounded allocation against nearest-node-per-line greedy."""

import random

from app.allocation import allocate


def greedy_shipments(demand, capacity, distances):
    remaining = {
        sku: {node: capacity.get(sku, {}).get(node, 0) for node in distances}
        for sku in demand
    }
    used = set()
    for sku, quantity in demand.items():
        left = quantity
        for node in sorted(distances, key=lambda value: (distances[value], value)):
            take = min(left, remaining[sku][node])
            if take:
                used.add(node)
                remaining[sku][node] -= take
                left -= take
            if left == 0:
                break
        if left:
            return None
    return len(used)


def main():
    random.seed(3107)
    cases = [
        (
            {"A": 1, "B": 1, "C": 1},
            {
                "A": {"W1": 10, "S7": 0, "W2": 1},
                "B": {"W1": 10, "S7": 0, "W2": 1},
                "C": {"W1": 0, "S7": 10, "W2": 1},
            },
            {"W1": 10, "S7": 5, "W2": 40},
        )
    ]
    for _ in range(99):
        nodes = [f"N{index}" for index in range(5)]
        skus = ["A", "B", "C", "D"]
        demand = {sku: 1 for sku in skus}
        capacity = {
            sku: {node: random.randint(0, 1) for node in nodes}
            for sku in skus
        }
        distances = {node: random.randint(1, 100) for node in nodes}
        cases.append((demand, capacity, distances))

    considered = 0
    greedy_split_cases = 0
    optimized_split_cases = 0
    for demand, capacity, distances in cases:
        baseline = greedy_shipments(demand, capacity, distances)
        result = allocate(demand, capacity, distances)
        if baseline is None or result is None:
            continue
        considered += 1
        greedy_split_cases += baseline > 1
        optimized_split_cases += result.shipments > 1
    if not considered or optimized_split_cases >= greedy_split_cases:
        raise SystemExit("FAIL: optimizer did not strictly beat the greedy split baseline")
    print(
        f"cases={considered} "
        f"greedy_split_rate={100 * greedy_split_cases / considered:.1f}% "
        f"optimized_split_rate={100 * optimized_split_cases / considered:.1f}%"
    )


if __name__ == "__main__":
    main()
