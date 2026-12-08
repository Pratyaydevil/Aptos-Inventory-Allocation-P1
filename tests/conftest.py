import os
import uuid

import httpx
import pytest


@pytest.fixture
def api_replicas():
    if not os.environ.get("DATABASE_URL"):
        pytest.skip("Set DATABASE_URL and start Docker Compose to run API integration tests")

    urls = ("http://localhost:8001", "http://localhost:8002")
    for url in urls:
        response = httpx.get(f"{url}/health", timeout=5)
        assert response.status_code == 200, response.text
    return urls


@pytest.fixture
def seed_inventory():
    def seed(url, nodes, stock):
        return httpx.post(
            f"{url}/inventory",
            headers={"Idempotency-Key": f"test-seed-{uuid.uuid4()}"},
            json={"nodes": nodes, "stock": stock},
            timeout=10,
        )

    return seed


@pytest.fixture
def inventory_position():
    def get_position(url, sku, node_id):
        response = httpx.get(f"{url}/inventory", timeout=10)
        response.raise_for_status()
        return next(
            row
            for row in response.json()
            if row["sku"] == sku and row["node_id"] == node_id
        )

    return get_position
