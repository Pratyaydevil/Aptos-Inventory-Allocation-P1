# P1 — Omnichannel inventory reservation

## Project overview

P1 is an omnichannel inventory reservation service. It accepts cart
reservations across multiple warehouse/store nodes, applies safety-stock
limits, minimizes shipment count and travel distance, and protects durable
stock counters across concurrent API replicas. Checkout is implemented as a
recoverable saga: the reservation remains held while payment is pending or
unknown, converts to sold stock when charged, or releases stock when declined.

PostgreSQL is the shared source of truth for inventory, reservations, orders,
payment-provider records, saga state, and idempotency responses. The two FastAPI
replicas are stateless; either replica can process work and resume it after a
process or API restart.

## Architecture

```mermaid
flowchart LR
    Client[Client / Postman] --> API1[API replica 1 :8001]
    Client --> API2[API replica 2 :8002]
    API1 --> PG[(PostgreSQL)]
    API2 --> PG
    API1 --> Worker[Background saga / expiry worker]
    API2 --> Worker
    Worker --> Payment[Mock payment provider]
    Payment --> PG
    Harness[Generate / benchmark / load / invariants] --> API1
    Harness --> API2
```

The background worker and API replicas share PostgreSQL rather than process-local
locks. PostgreSQL row locks and transactions prevent overselling and make saga
progress recoverable across replica restarts.

## Tech stack

- Python 3.12
- FastAPI and Pydantic
- PostgreSQL 17
- Psycopg 3
- Docker and Docker Compose
- pytest and HTTPX

## Prerequisites

- Docker Desktop or Docker Engine
- Docker Compose v2 (`docker compose`)
- Python 3.12 for the local harness and pytest commands
- Bash-compatible terminal (Git Bash or WSL on Windows)

## Configuration

The Compose services use the following database configuration:

| Variable | Default / Compose value | Purpose |
|---|---|---|
| `DATABASE_URL` | `postgresql://aptos:aptos@localhost:5432/inventory` | PostgreSQL connection string |
| API port | `8001` / `8002` externally | Public replica endpoints |
| PostgreSQL port | `5432` | Local database port |

Local Python commands use `localhost:5432`. Containers use `db:5432`.

Two API replicas share PostgreSQL. Reservation writes lock only the requested SKU/node rows and maintain durable stock counters; checkout runs as a recoverable saga. See [DESIGN.md](./DESIGN.md) for consistency choices, failure handling, optimization limits, and deliberate omissions.

## Run

The commands below use Bash syntax (for example, Git Bash, WSL, or a Bash terminal in VS Code). Requires Docker Compose v2. Run them from the project directory:

```bash
docker compose up --build
```

The API is available at `http://localhost:8001` and `http://localhost:8002`. PostgreSQL starts empty. Seed sample inventory and check it:

```bash
python -m pip install -r requirements.txt
python harness/generate.py --url http://localhost:8001
python -m harness.allocation_benchmark
python harness/invariants.py --url http://localhost:8002
```

## API walk-through

### API reference

| Method | Endpoint | Purpose |
|---|---|---|
| `POST` | `/inventory` | Seed or replace inactive inventory |
| `GET` | `/inventory` | Report physical, reserved, sold, and online availability |
| `POST` | `/reservations` | Create a five-minute stock hold |
| `POST` | `/checkout` | Create an order and start checkout processing |
| `GET` | `/orders/{order_id}` | Read checkout, reservation, and fulfilment state |
| `GET` | `/health` | Check API/database health |

Write endpoints require a unique `Idempotency-Key` header. A replay with the
same key and operation returns the original status and JSON body. Reusing a key
for another operation returns `409 IDEMPOTENCY_KEY_REUSED`.

| Endpoint | Request body | Success | Main errors |
|---|---|---|---|
| `POST /inventory` | `{"nodes":[...],"stock":[...]}` | `201` | `422 SAFETY_STOCK_EXCEEDS_STOCK`, `409 INVENTORY_ALREADY_IN_USE` |
| `POST /reservations` | `{"lines":[{"sku":"...","quantity":1}]}` | `201` with allocation details | `409 OUT_OF_STOCK` |
| `POST /checkout` | `{"reservation_id":"<uuid>"}` | `202` with `order_id` | `409 RESERVATION_NOT_ACTIVE` |
| `GET /orders/{order_id}` | No body | `200` | `404 ORDER_NOT_FOUND` |

All write endpoints also return `422` for missing/invalid headers or request
fields. Database failures return `500 DATABASE_ERROR`.

### Reservation lifecycle

```mermaid
stateDiagram-v2
    [*] --> HELD: stock reserved
    HELD --> CHECKOUT_PENDING: checkout created
    HELD --> EXPIRED: five-minute expiry
    HELD --> RELEASED: confirmed decline
    CHECKOUT_PENDING --> CONSUMED: payment charged
    CHECKOUT_PENDING --> RELEASED: payment declined
    [*] --> EXPIRED
```

An active reservation has `HELD` status. Checkout changes it to
`CHECKOUT_PENDING`; an expiry or decline releases all persisted reservation
lines. A successful charge converts reserved quantities to sold quantities and
marks the reservation `CONSUMED`.

### Checkout lifecycle

```mermaid
stateDiagram-v2
    [*] --> CHECKOUT_PENDING
    CHECKOUT_PENDING --> PAYMENT_UNKNOWN: timed-out request
    PAYMENT_UNKNOWN --> CONFIRMED: provider later reports charge
    PAYMENT_UNKNOWN --> PAYMENT_DECLINED: provider later reports decline
    CHECKOUT_PENDING --> CONFIRMED: payment charged
    CHECKOUT_PENDING --> PAYMENT_DECLINED: payment declined
```

### Database design

| Table | Responsibility |
|---|---|
| `nodes` | Fulfilment-node identifiers and distance |
| `inventory` | Initial, reserved, sold, and safety-stock counters |
| `reservations` | Hold lifecycle and expiry |
| `reservation_lines` | Exact SKU/node quantities assigned to a hold |
| `orders` | Checkout state and reservation relationship |
| `order_fulfilment` | Confirmed SKU/node allocations |
| `mock_payments` | Idempotent provider outcome and reconciliation delay |
| `idempotency_keys` | Operation binding and replayed status/body |

All write endpoints require a unique `Idempotency-Key`. Retrying the same key and operation returns the original HTTP status and JSON body.

1. `POST /inventory` with node distances and stock rows. This endpoint exists for repeatable local setup.
2. `POST /reservations` with `{"lines":[{"sku":"SKU-000","quantity":1}]}`. Returns `201`, its safety-aware hold placement, optimizer bound status, and a five-minute expiry.
3. `POST /checkout` with `{"reservation_id":"..."}`. Returns `202` with an order ID. Poll `GET /orders/{order_id}` until `CONFIRMED`, `PAYMENT_DECLINED`, or `PAYMENT_UNKNOWN`.
4. `GET /inventory` reports physical and online availability.

Example:

```bash
hold=$(curl -fsS -X POST http://localhost:8001/reservations \
  -H "Idempotency-Key: cart-001" \
  -H "Content-Type: application/json" \
  -d '{"lines":[{"sku":"SKU-000","quantity":1}]}')
printf '%s\n' "$hold"

reservation_id=$(printf '%s' "$hold" | python -c 'import json,sys; print(json.load(sys.stdin)["reservation_id"])')
curl -fsS -X POST http://localhost:8002/checkout \
  -H "Idempotency-Key: checkout-001" \
  -H "Content-Type: application/json" \
  -d "{\"reservation_id\":\"$reservation_id\"}"
```

## Test guide

Run the API from one terminal with `docker compose up --build`; use a second Bash terminal for tests. The examples below assume the sample inventory has been seeded with `harness/generate.py`. To start with a clean database, stop the services and remove this project's database volume:

```bash
docker compose down -v
docker compose up --build
```

In the second terminal, install test dependencies and seed the sample dataset:

```bash
python -m pip install -r requirements.txt
python harness/generate.py --url http://localhost:8001
```

### Automated checks

```bash
curl -fsS http://localhost:8001/health
curl -fsS http://localhost:8002/health
python -m pytest -q
DATABASE_URL="postgresql://aptos:aptos@localhost:5432/inventory" \
  python -m pytest -q -m "not slow"
DATABASE_URL="postgresql://aptos:aptos@localhost:5432/inventory" \
  python -m pytest -q tests/test_postgres_concurrency.py::test_last_unit_race_across_two_replicas
python -m harness.allocation_benchmark
python harness/load.py --url http://localhost:8001 --requests 5000 --workers 32
python harness/invariants.py --url http://localhost:8002
```

Keep both Compose replicas running for the API integration tests. The fast integration suite exercises inventory, safety stock, allocation, idempotency, and checkout. Run the five-minute expiry test separately:

```bash
DATABASE_URL="postgresql://aptos:aptos@localhost:5432/inventory" \
  python -m pytest -q tests/test_reservation_expiry_api.py
```

The targeted two-replica race seeds one unit, synchronizes requests to ports 8001 and 8002, and asserts one `201`, one `409 OUT_OF_STOCK`, and no oversell. The first pytest command runs unit tests; the second enables API integration tests and excludes the slow expiry case. The benchmark compares the optimizer with nearest-node-per-line greedy. The load test alternates requests between both replicas; afterward, the invariant checker verifies stock conservation and safety stock across every SKU/node.

The checkout replay test verifies that concurrent requests on two replicas
receive the same order, that an unknown payment remains reserved, and that the
saga reaches `CONFIRMED` or `PAYMENT_DECLINED` without leaking stock.

## Troubleshooting

- **Port already in use:** stop another process on ports `8001`, `8002`, or
  `5432`, or change the Compose host ports.
- **Database connection failure:** wait for the `db` health check or run
  `docker compose ps`; verify `DATABASE_URL` for direct Python tests.
- **Empty inventory:** seed it with `python harness/generate.py --url
  http://localhost:8001`.
- **Docker startup failure:** confirm Docker Desktop/Engine is running and run
  `docker compose up --build`.
- **Checkout remains pending:** inspect API and worker logs with
  `docker compose logs api1 api2 db`, and check the persisted `orders`,
  `reservations`, and `mock_payments` rows.
- **Stale test database:** stop containers and remove only this project's
  named volume with `docker compose down -v`, then start and reseed.

## Submission layout

The repository contains the application under `app/`, API and concurrency tests
under `tests/`, repeatable harnesses under `harness/`, container configuration
at `compose.yaml`, and design rationale at `DESIGN.md`.

### P1 worked-example checks

| Scenario | How to test | Expected result |
|---|---|---|
| Hold and expiry | Reserve 3 units from a dedicated 10-unit SKU. Check `GET /inventory` immediately and again after 5 minutes. | Online availability drops by 3 while held; the worker expires the hold without an API call and availability returns to 10. |
| Last-unit race | Run `test_last_unit_race_across_two_replicas` above; it seeds one unit and sends simultaneous requests to ports 8001 and 8002 with different keys. | Exactly one request returns `201`; the other returns `409 OUT_OF_STOCK`. Inventory shows one reserved unit, zero sold, and zero available. |
| Payment declined | Submit checkout for a held reservation and poll `GET /orders/{order_id}`. | The order reaches `PAYMENT_DECLINED`; its reservation is `RELEASED`, no fulfilment is recorded, and stock is available again. |
| Payment unknown | Poll the order frequently after checkout; the mock provider exposes an unknown result temporarily before reconciliation. | While status is `PAYMENT_UNKNOWN`, stock remains reserved and the order is not confirmed. Reconciliation eventually confirms a charge or releases a decline. |
| Fewest shipments | Run `python -m pytest -q tests/test_allocation.py` and `python -m harness.allocation_benchmark`. | The A/B/C fixture chooses W2 for all lines (one shipment), rather than the two nearer nodes selected by greedy. |
| Safety stock | The allocation test requests 2 units where a store has 3 physical units and 2 safety units, while a warehouse has capacity. | The store contributes at most 1 online unit; the 2-unit request is fulfilled from the warehouse. |
| Idempotent replay | Repeat a write with the exact same `Idempotency-Key` and request body, including checkout. | The replay returns the original status/body and does not create another reservation or order. Reusing the key for another operation returns `409`. |
| Crash during checkout | Start the load test, kill `api1` during processing, then restart it. After the load run completes, run the invariant checker. | The surviving worker or restarted replica resumes persisted work; eventually there are no leaked reservations and stock invariants hold. |

Manual reservation replay against the seeded sample:

```bash
body='{"lines":[{"sku":"SKU-000","quantity":1}]}'
key="replay-demo-$$"
first=$(curl -fsS -X POST http://localhost:8001/reservations \
  -H "Idempotency-Key: $key" \
  -H "Content-Type: application/json" \
  -d "$body")
second=$(curl -fsS -X POST http://localhost:8002/reservations \
  -H "Idempotency-Key: $key" \
  -H "Content-Type: application/json" \
  -d "$body")
test "$first" = "$second" && echo "PASS: replay returned the original response"
```

Payment outcomes are selected deterministically from the generated order ID, not through a test-only API switch. A single checkout may not produce a decline or timeout; submit multiple checkouts and poll each order to observe both paths. The unknown state is temporary because the mock provider resolves it after its status becomes visible.

To exercise replica recovery, run the load test in one terminal and, while it is active, run this in another:

```bash
docker compose kill -s KILL api1
docker compose up -d api1
```

After the load test completes, run `python harness/invariants.py --url http://localhost:8002`. The load harness waits up to 6 minutes for reservations to finish processing. `docker compose down -v` removes the named database volume so the sample 1,200-unit dataset can be reseeded. The harness scripts are separate from application code: `invariants.py` checks stock conservation and safety floors; `load.py` creates concurrent holds and checkouts across both replicas.

There is no customer-initiated reservation-cancellation endpoint in the current API. Reservations are released automatically after expiry or a confirmed payment decline; the expiry test covers the former and the checkout test covers the latter when that simulated outcome occurs.

## Known limits / next week

The mock provider persists in the same database, so it tests idempotent unknown-outcome recovery but not network partitions to a separately operated payment service. Search is bounded at 100,000 states and may return a feasible, non-optimal allocation with an explicit `optimal=false`. The load driver uses one-SKU baskets by default; extend it with mixed-SKU generated baskets and an invariant check during replica termination. Next, I would add a dedicated provider adapter with webhook reconciliation, customer-specific distance matrices, inventory replenishment, and measured hot-SKU sharding only if profiling shows row contention is the bottleneck.
