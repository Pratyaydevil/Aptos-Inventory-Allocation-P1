from app.allocation import allocate
from app.explanations import build_allocation_explanation


def test_explanation_identifies_why_a_selected_node_is_required():
    demand = {"A": 1, "B": 1, "C": 1}
    capacity = {
        "A": {"W1": 10, "S7": 0, "W2": 1},
        "B": {"W1": 10, "S7": 0, "W2": 1},
        "C": {"W1": 0, "S7": 10, "W2": 1},
    }
    distances = {"W1": 10, "S7": 5, "W2": 40}
    result = allocate(demand, capacity, distances)
    assert result is not None

    explanation = build_allocation_explanation(
        demand, capacity, distances, result
    )

    assert explanation["optimal"] is True
    assert explanation["shipments"] == 1
    assert explanation["total_distance_km"] == 40
    assert explanation["selected_nodes"] == [
        {
            "node_id": "W2",
            "distance_km": 40,
            "lines": [
                {"sku": "A", "quantity": 1, "online_capacity_at_reservation": 1},
                {"sku": "B", "quantity": 1, "online_capacity_at_reservation": 1},
                {"sku": "C", "quantity": 1, "online_capacity_at_reservation": 1},
            ],
            "critical_lines": [
                {
                    "sku": "A",
                    "requested_quantity": 1,
                    "capacity_without_node": 0,
                    "shortfall": 1,
                },
                {
                    "sku": "B",
                    "requested_quantity": 1,
                    "capacity_without_node": 0,
                    "shortfall": 1,
                },
                {
                    "sku": "C",
                    "requested_quantity": 1,
                    "capacity_without_node": 0,
                    "shortfall": 1,
                },
            ],
            "reason": (
                "Needed by this selected node set for SKU A, SKU B, SKU C: "
                "removing it leaves insufficient capacity among the other "
                "selected nodes."
            ),
        }
    ]
