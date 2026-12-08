# P1 - Omnichannel inventory allocation

## Project overview

P1 is an omnichannel inventory allocation and reservation service. It places
cart lines across warehouse and store nodes while respecting safety stock,
minimizing shipment count, and then minimizing distance. Checkout uses a
recoverable saga: inventory stays reserved while payment is pending or unknown,
becomes sold after a charge, and is released after a decline.

## Architecture

<!-- mermaid-checked: no \n, no em-dash/en-dash, no {} in labels, subgraphs are id["label"], arrows are -->|"label"|, all subgraphs closed by end, ids unique -->
```mermaid
flowchart TD
    subgraph Clients["Clients and test harness"]
        User["API client"]
        Harness["Python harness"]
    end
    subgraph Services["FastAPI replicas"]
        ApiOne["Replica 1 with API and worker"]
        ApiTwo["Replica 2 with API and worker"]
    end
    subgraph Logic["Application modules"]
        Allocator["Allocation optimizer"]
        Saga["Saga and expiry processing"]
        Payment["Deterministic mock payment"]
    end
    subgraph Persistence["Shared durable data"]
        Db[("PostgreSQL 17")]
    end

    User -->|"HTTP requests"| ApiOne
    User -->|"HTTP requests"| ApiTwo
    Harness -->|"load and checks"| ApiOne
    Harness -->|"load and checks"| ApiTwo
    ApiOne -->|"reservation placement"| Allocator
    ApiTwo -->|"reservation placement"| Allocator
    ApiOne -->|"API transactions"| Db
    ApiTwo -->|"API transactions"| Db
    ApiOne -->|"background tasks"| Saga
    ApiTwo -->|"background tasks"| Saga
    Saga -->|"charge or reconcile"| Payment
    Saga -->|"save order and stock state"| Db
    Payment -->|"persist payment result"| Db
```

Each replica runs the HTTP API and its own background saga and expiry worker.
Both replicas use PostgreSQL as the shared source of truth; inventory
consistency does not depend on process-local locks. The payment integration is
a deterministic mock stored in the same database, not a separate payment
service.

### Component relationships

<!-- mermaid-checked: no \n, no em-dash/en-dash, no {} in labels, subgraphs are id["label"], arrows are -->|"label"|, all subgraphs closed by end, ids unique -->
```mermaid
flowchart LR
    subgraph ApiLayer["HTTP entry point"]
        cMain["app.main FastAPI routes"]
    end
    subgraph BusinessLayer["Application logic"]
        cAllocation["app.allocation optimizer"]
        cWorker["app.worker saga and expiry"]
        cPayment["app.payments mock adapter"]
        cIdempotency["Idempotency handling"]
    end
    subgraph DataLayer["Data access"]
        cDb["app.db Psycopg connection"]
        cPostgres[("PostgreSQL schema")]
    end

    cMain -->|"requests placement"| cAllocation
    cMain -->|"reads and writes state"| cDb
    cMain -->|"stores replay result"| cIdempotency
    cIdempotency -->|"uses transactions"| cDb
    cWorker -->|"loads and updates orders"| cDb
    cWorker -->|"charges or reconciles"| cPayment
    cPayment -->|"stores provider state"| cDb
    cDb -->|"SQL transactions"| cPostgres
```

### Technology stack summary

| Layer | Technology | Version | Purpose |
|---|---|---|---|
| Runtime | Python | 3.12 | API, workers, and local harness |
| HTTP API | FastAPI | 0.115.12 | REST endpoints and application lifecycle |
| Request validation | Pydantic | 2.11.3 | Validate request models |
| Database access | Psycopg | 3.2.6 | PostgreSQL connections and transactions |
| Persistence | PostgreSQL | 17 | Shared durable inventory and saga state |
| Containers | Docker Compose | v2 | Run the database and two API replicas |
| Tests | pytest and HTTPX | 8.3.5 / 0.28.1 | Unit and API integration tests |

### Data storage and architectural decisions

PostgreSQL stores inventory counters, reservations and lines, orders,
fulfilment, idempotency responses, and mock payment outcomes. There is no cache
or message broker. Row-locked inventory transactions protect concurrent
reservations; persisted order and payment state lets either replica continue
recovery after a restart. The allocation optimizer uses bounded branch and
bound (up to 100,000 search states) and reports when it cannot prove optimality.

See [DESIGN.md](./DESIGN.md) for consistency and failure-mode details, and the
[detailed architecture report](./.github/modernize/assessment/engines/facts/architecture-diagram.md)
for the component inventory.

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

Reservation writes lock only the requested SKU/node rows and maintain durable
stock counters. Checkout runs as a recoverable saga. See [DESIGN.md](./DESIGN.md)
for consistency choices, failure handling, optimization limits, and deliberate
omissions.

## Run

The commands below use Bash syntax (for example, Git Bash, WSL, or a Bash
terminal in VS Code). Run them from the project directory. Start the services
in one terminal:

```bash
docker compose up --build
```

In a second terminal, install the Python packages, seed the sample inventory,
and run the initial checks. The default dataset contains 1,200 units total
across 50 SKUs and 15 nodes.

```bash
python -m pip install -r requirements.txt
python harness/generate.py --url http://localhost:8001
python -m harness.allocation_benchmark
python harness/invariants.py --url http://localhost:8002
```

## Bash command reference

Run these commands from the repository root in Git Bash, WSL, or another
Bash-compatible terminal. The test and harness commands assume the Docker
services are running; API integration checks also need both replicas.

### Start, stop, and inspect services

| Command | Meaning |
|---|---|
| `docker compose up --build` | Build the API image if needed, then start PostgreSQL and both API replicas in the foreground. |
| `docker compose up -d --build` | Build and start the same services in the background. |
| `docker compose ps` | Show whether the database and API containers are running and healthy. |
| `docker compose logs api1 api2 db` | Show service logs to investigate startup, database, or checkout problems. |
| `docker compose down` | Stop and remove this project's containers and network; keep the database volume. |
| `docker compose down -v` | Stop the services and delete this project's database volume so the database starts empty next time. This removes its stored data. |
| `docker compose kill -s KILL api1` | Force-stop only `api1`; used to test recovery while `api2` remains available. |
| `docker compose up -d api1` | Start/recreate `api1` in the background after the replica-recovery test. |

### Install, seed, and inspect inventory

| Command | Meaning |
|---|---|
| `python -m pip install -r requirements.txt` | Install the Python packages used by the API, harnesses, and tests. |
| `python harness/generate.py --url http://localhost:8001` | Create the default sample dataset (50 SKUs, 15 nodes, 1,200 units total) through API replica 1. |
| `python harness/generate.py --url http://localhost:8001 --skus 20 --nodes 5 --stock-units 500 --seed 73` | Generate a smaller/custom dataset; `--seed` makes generated data repeatable. |
| `curl -fsS http://localhost:8001/health` | Check that replica 1 can reach PostgreSQL; `-f` treats HTTP errors as failures, `-sS` keeps output quiet except errors. |
| `curl -fsS http://localhost:8002/health` | Perform the same health check against replica 2. |
| `curl -fsS http://localhost:8001/inventory` | Print current inventory availability as JSON. |

The generator accepts `--url`, `--skus`, `--nodes`, `--stock-units`, and
`--seed`. Use `python harness/generate.py --help` to display those options.

### Test, benchmark, and verify

| Command | Meaning |
|---|---|
| `python -m pytest -q` | Run all tests; API integration tests are skipped when their required services are unavailable. |
| `DATABASE_URL="postgresql://aptos:aptos@localhost:5432/inventory" python -m pytest -q -m "not slow"` | Run tests marked for the local PostgreSQL integration environment, excluding slow tests. The variable applies only to this command. |
| `DATABASE_URL="postgresql://aptos:aptos@localhost:5432/inventory" python -m pytest -q tests/test_postgres_concurrency.py::test_last_unit_race_across_two_replicas` | Run the focused two-replica last-unit race test to check that concurrent reservations cannot oversell. |
| `DATABASE_URL="postgresql://aptos:aptos@localhost:5432/inventory" python -m pytest -q tests/test_reservation_expiry_api.py` | Run the five-minute reservation expiry test; it takes at least five minutes. |
| `python -m pytest -q tests/test_allocation.py` | Run allocation and shipment-optimization tests. |
| `python -m harness.allocation_benchmark` | Compare the allocation optimizer with the nearest-node-per-line greedy approach. |
| `python harness/invariants.py --url http://localhost:8002` | Check stock conservation and safety-stock invariants through replica 2. |
| `python harness/load.py --url http://localhost:8001 --requests 5000 --workers 32` | Generate concurrent reservation/checkout traffic, using the default second replica and 50 SKUs, then wait for work to finish. |
| `python harness/load.py --help` | Show load-test options, including the second API URL, request count, worker count, SKU count, and completion wait limit. |

The load harness accepts `--url`, `--url2`, `--requests`, `--workers`,
`--skus`, and `--wait-seconds`. The invariant checker accepts `--url`.

### Try the reservation and checkout API

These commands reserve one sample item, extract its reservation ID, then start
checkout through the other replica. `curl -X POST` sends a POST request,
`-H` sets a request header, and `-d` supplies the JSON body.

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

`hold=$(...)` saves the reservation response in a shell variable;
`printf` displays it; the `python -c` command parses JSON and extracts the ID.
The checkout request uses that ID. Poll its returned order ID with
`curl -fsS http://localhost:8001/orders/<order-id>` to follow progress.

### Check idempotent replay

This sends the same reservation twice to different replicas with the same key.
The final `test` command compares the response bodies and prints success only
when both calls replay the same result.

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

`$$` expands to the current shell process ID, giving this example a mostly
unique key. Use a fresh key for a new request; idempotency records persist in
the database.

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

### Bash commands for every API method

Run this example from Git Bash, WSL, or another Bash-compatible terminal while
Docker Compose is running. It creates a unique SKU and node, then carries the
reservation ID and order ID through checkout. The `Idempotency-Key` values are
unique to this run; keep the commands in the same terminal session.

```bash
# GET /health: verify this API replica can reach PostgreSQL.
curl -fsS http://localhost:8001/health

# POST /inventory: seed one node and ten units, with two units as safety stock.
RUN_ID="$(date +%s)-$$"
API_URL="http://localhost:8001"
NODE_ID="demo-node-$RUN_ID"
SKU="demo-sku-$RUN_ID"
curl -fsS -X POST "$API_URL/inventory" \
  -H "Idempotency-Key: inventory-$RUN_ID" \
  -H "Content-Type: application/json" \
  -d "{\"nodes\":[{\"node_id\":\"$NODE_ID\",\"distance_km\":3.5}],\"stock\":[{\"sku\":\"$SKU\",\"node_id\":\"$NODE_ID\",\"quantity\":10,\"safety_stock\":2}]}"

# GET /inventory: inspect physical, reserved, sold, and online quantities.
curl -fsS "$API_URL/inventory"

# POST /reservations: hold two units of the SKU and save the returned reservation ID.
HOLD="$(curl -fsS -X POST "$API_URL/reservations" \
  -H "Idempotency-Key: reservation-$RUN_ID" \
  -H "Content-Type: application/json" \
  -d "{\"lines\":[{\"sku\":\"$SKU\",\"quantity\":2}] }")"
printf '%s\n' "$HOLD"
RESERVATION_ID="$(printf '%s' "$HOLD" | python -c 'import json,sys; print(json.load(sys.stdin)["reservation_id"])')"

# POST /checkout: start checkout for that active reservation and save the order ID.
ORDER="$(curl -fsS -X POST "$API_URL/checkout" \
  -H "Idempotency-Key: checkout-$RUN_ID" \
  -H "Content-Type: application/json" \
  -d "{\"reservation_id\":\"$RESERVATION_ID\"}")"
printf '%s\n' "$ORDER"
ORDER_ID="$(printf '%s' "$ORDER" | python -c 'import json,sys; print(json.load(sys.stdin)["order_id"])')"

# GET /orders/{order_id}: check the order's current status and fulfilment.
curl -fsS "$API_URL/orders/$ORDER_ID"
```

The checkout response is asynchronous: the final command may initially show
`CHECKOUT_PENDING` or `PAYMENT_UNKNOWN`. Repeat the `GET /orders/$ORDER_ID`
command to observe `CONFIRMED` or `PAYMENT_DECLINED`. The reservation endpoint
returns `409 OUT_OF_STOCK` if online stock is insufficient. Run the inventory
seed with a fresh `RUN_ID` each time so it does not overwrite inventory that is
already reserved or sold.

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
| Last-unit race | Run `test_last_unit_race_across_two_replicas` above; it seeds one unit and sends simultaneous reservation requests to ports 8001 and 8002 with different keys. | Exactly one reservation returns `201`; the other returns `409 OUT_OF_STOCK`. Inventory shows one reserved unit, zero sold, and zero available. |
| Payment declined | Submit checkout for a held reservation and poll `GET /orders/{order_id}`. | The order reaches `PAYMENT_DECLINED`; its reservation is `RELEASED`, no fulfilment is recorded, and stock is available again. |
| Payment unknown | Poll the order frequently after checkout; the mock provider exposes an unknown result temporarily before reconciliation. | While status is `PAYMENT_UNKNOWN`, stock remains reserved and the order is not confirmed. Reconciliation eventually confirms a charge or releases a decline. |
| Fewest shipments | Run `python -m pytest -q tests/test_allocation.py` and `python -m harness.allocation_benchmark`. | The A/B/C fixture chooses W2 for all lines (one shipment), rather than the two nearer nodes selected by greedy. |
| Safety stock | The allocation test requests 2 units where a store has 3 physical units and 2 safety units, while a warehouse has capacity. | The store contributes at most 1 online unit; the 2-unit request is fulfilled from the warehouse. |
| Idempotent replay | Repeat a write with the exact same `Idempotency-Key` and request body, including checkout. | The replay returns the original status/body and does not create another reservation or order. Reusing the key for another operation returns `409`. |
| Crash during checkout | Start the load test, kill `api1` during processing, then restart it. After the load run completes, run the invariant checker. | The surviving worker or restarted replica resumes persisted work; eventually there are no leaked reservations and stock invariants hold. |

Manual scenario scripts and Definition-of-done checks have moved to
[the manual testing guide](./docs%28for%20testing%20worked%20example%29/manual-testing.md).

## Known limits / next week

The mock provider persists in the same database, so it tests idempotent unknown-outcome recovery but not network partitions to a separately operated payment service. Search is bounded at 100,000 states and may return a feasible, non-optimal allocation with an explicit `optimal=false`. The load driver uses one-SKU baskets by default; extend it with mixed-SKU generated baskets and an invariant check during replica termination. Next, I would add a dedicated provider adapter with webhook reconciliation, customer-specific distance matrices, inventory replenishment, and measured hot-SKU sharding only if profiling shows row contention is the bottleneck.
