from __future__ import annotations

from typing import Mapping

from app.allocation import Allocation


def build_allocation_explanation(
    demand: Mapping[str, int],
    capacity: Mapping[str, Mapping[str, int]],
    distance_km: Mapping[str, float],
    allocation: Allocation,
) -> dict:
    selected_nodes = sorted(
        {
            node
            for sku_allocation in allocation.quantities.values()
            for node in sku_allocation
        },
        key=lambda node: (distance_km[node], node),
    )
    nodes = []

    for node in selected_nodes:
        lines = [
            {
                "sku": sku,
                "quantity": quantity,
                "online_capacity_at_reservation": capacity.get(sku, {}).get(
                    node, 0
                ),
            }
            for sku in sorted(demand)
            if (quantity := allocation.quantities.get(sku, {}).get(node, 0)) > 0
        ]
        critical_lines = []
        for sku in sorted(demand):
            capacity_without_node = sum(
                capacity.get(sku, {}).get(other_node, 0)
                for other_node in selected_nodes
                if other_node != node
            )
            shortfall = demand[sku] - capacity_without_node
            if shortfall > 0:
                critical_lines.append(
                    {
                        "sku": sku,
                        "requested_quantity": demand[sku],
                        "capacity_without_node": capacity_without_node,
                        "shortfall": shortfall,
                    }
                )

        if critical_lines:
            skus = ", ".join(
                f"SKU {line['sku']}" for line in critical_lines
            )
            reason = (
                f"Needed by this selected node set for {skus}: removing it "
                "leaves insufficient capacity among the other selected nodes."
            )
        elif not allocation.optimal:
            reason = (
                "Included in the best feasible placement found; the search "
                "limit prevented proof of a globally optimal node set."
            )
        else:
            reason = (
                "Part of the minimum-shipment solution; total distance is the "
                "tie-break objective."
            )

        nodes.append(
            {
                "node_id": node,
                "distance_km": distance_km[node],
                "lines": lines,
                "critical_lines": critical_lines,
                "reason": reason,
            }
        )

    return {
        "objective": {
            "primary": "minimize shipment count",
            "secondary": "minimize total distance across selected nodes",
        },
        "optimal": allocation.optimal,
        "searched_states": allocation.searched_states,
        "shipments": allocation.shipments,
        "total_distance_km": allocation.total_distance_km,
        "selected_nodes": nodes,
    }
