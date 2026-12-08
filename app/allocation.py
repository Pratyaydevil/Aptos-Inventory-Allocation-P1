from __future__ import annotations

from dataclasses import dataclass
from math import ceil
from typing import Mapping


@dataclass(frozen=True)
class Allocation:
    quantities: dict[str, dict[str, int]]
    shipments: int
    total_distance_km: float
    searched_states: int
    optimal: bool


def allocate(
    demand: Mapping[str, int],
    capacity: Mapping[str, Mapping[str, int]],
    distance_km: Mapping[str, float],
    *,
    search_limit: int = 100_000,
) -> Allocation | None:
    """Find a minimum-shipment feasible node set, then minimize its distance.

    The bounded branch-and-bound search considers node subsets. If the bound is
    reached, the best feasible solution found so far is returned with optimal
    set to False.
    """
    skus = tuple(sorted(sku for sku, qty in demand.items() if qty > 0))
    if not skus:
        return Allocation({}, 0, 0.0, 0, True)

    nodes = tuple(
        sorted(
            (
                node
                for node in distance_km
                if any(capacity.get(sku, {}).get(node, 0) > 0 for sku in skus)
            ),
            key=lambda node: (
                -sum(
                    min(demand[sku], capacity.get(sku, {}).get(node, 0))
                    for sku in skus
                ),
                distance_km[node],
                node,
            ),
        )
    )
    if not nodes:
        return None

    best_nodes: tuple[str, ...] | None = None
    best_distance = float("inf")
    searched = 0
    bounded = False

    # A greedy feasible set gives branch-and-bound a useful upper bound.
    greedy_nodes: list[str] = []
    remaining = {sku: demand[sku] for sku in skus}
    for node in nodes:
        if all(qty <= 0 for qty in remaining.values()):
            break
        if any(capacity.get(sku, {}).get(node, 0) > 0 and remaining[sku] > 0 for sku in skus):
            greedy_nodes.append(node)
            for sku in skus:
                remaining[sku] -= capacity.get(sku, {}).get(node, 0)
    if all(qty <= 0 for qty in remaining.values()):
        best_nodes = tuple(greedy_nodes)
        best_distance = sum(distance_km[node] for node in best_nodes)

    suffix = [{sku: 0 for sku in skus} for _ in range(len(nodes) + 1)]
    for index in range(len(nodes) - 1, -1, -1):
        suffix[index] = {
            sku: suffix[index + 1][sku] + capacity.get(sku, {}).get(nodes[index], 0)
            for sku in skus
        }

    def search(index: int, selected: tuple[str, ...], totals: dict[str, int], dist: float) -> None:
        nonlocal best_nodes, best_distance, searched, bounded
        if searched >= search_limit:
            bounded = True
            return
        searched += 1

        if all(totals[sku] >= demand[sku] for sku in skus):
            if (
                best_nodes is None
                or len(selected) < len(best_nodes)
                or (len(selected) == len(best_nodes) and dist < best_distance)
            ):
                best_nodes = selected
                best_distance = dist
            return

        if index >= len(nodes) or (best_nodes is not None and len(selected) >= len(best_nodes)):
            return

        lower_bound = 0
        for sku in skus:
            deficit = demand[sku] - totals[sku]
            remaining_capacity = suffix[index][sku]
            if remaining_capacity < deficit:
                return
            if deficit > 0:
                maximum_single = max(
                    (capacity.get(sku, {}).get(node, 0) for node in nodes[index:]),
                    default=0,
                )
                if maximum_single == 0:
                    return
                lower_bound = max(lower_bound, ceil(deficit / maximum_single))
        if best_nodes is not None and len(selected) + lower_bound > len(best_nodes):
            return

        node = nodes[index]
        next_totals = {
            sku: totals[sku] + capacity.get(sku, {}).get(node, 0)
            for sku in skus
        }
        search(index + 1, selected + (node,), next_totals, dist + distance_km[node])
        if not bounded:
            search(index + 1, selected, totals, dist)

    search(0, (), {sku: 0 for sku in skus}, 0.0)
    if best_nodes is None:
        return None

    assigned: dict[str, dict[str, int]] = {}
    for sku in skus:
        qty_left = demand[sku]
        sku_assignment: dict[str, int] = {}
        for node in sorted(best_nodes, key=lambda value: (distance_km[value], value)):
            take = min(qty_left, capacity.get(sku, {}).get(node, 0))
            if take:
                sku_assignment[node] = take
                qty_left -= take
            if qty_left == 0:
                break
        if qty_left:
            return None
        assigned[sku] = sku_assignment

    used_nodes = {
        node for sku_assignment in assigned.values() for node in sku_assignment
    }
    return Allocation(
        quantities=assigned,
        shipments=len(used_nodes),
        total_distance_km=sum(distance_km[node] for node in used_nodes),
        searched_states=searched,
        optimal=not bounded,
    )
