from app.allocation import allocate


def test_fewest_shipments_beats_nearest_per_line_greedy():
    result = allocate(
        {"A": 1, "B": 1, "C": 1},
        {
            "A": {"W1": 10, "S7": 0, "W2": 1},
            "B": {"W1": 10, "S7": 0, "W2": 1},
            "C": {"W1": 0, "S7": 10, "W2": 1},
        },
        {"W1": 10, "S7": 5, "W2": 40},
    )
    assert result is not None
    assert result.shipments == 1
    assert result.quantities == {"A": {"W2": 1}, "B": {"W2": 1}, "C": {"W2": 1}}
    assert result.total_distance_km == 40
    assert result.optimal


def test_capacity_accounts_for_safety_stock_before_assignment():
    result = allocate(
        {"A": 2},
        {"A": {"Store": 1, "Warehouse": 2}},
        {"Store": 1, "Warehouse": 10},
    )
    assert result is not None
    assert result.quantities == {"A": {"Warehouse": 2}}


def test_returns_no_solution_when_online_capacity_is_insufficient():
    assert allocate(
        {"A": 2},
        {"A": {"S7": 1}},
        {"S7": 1},
    ) is None


def test_search_bound_is_reported_without_losing_feasible_solution():
    result = allocate(
        {"A": 1},
        {"A": {"W1": 1, "W2": 1}},
        {"W1": 1, "W2": 2},
        search_limit=1,
    )
    assert result is not None
    assert result.shipments == 1
    assert not result.optimal
