# P1 design: inventory, allocation, and checkout

P1 is a Python 3.12 and FastAPI service that reserves inventory across store
and warehouse nodes. Two API replicas share PostgreSQL, which is the durable
source of truth for stock, reservations, orders, idempotency, and payment
simulation state.

## Runtime architecture

Both Compose API containers run the same application. Each starts its own
background worker for checkout processing and reservation expiry. Allocation
and payment handling are Python modules inside the API application, not
separately deployed services. The payment integration is deterministic mock
logic backed by PostgreSQL; there is no external payment gateway, cache, or
message broker.

<!-- mermaid-checked: no \n, no em-dash/en-dash, no {} in labels, subgraphs are id["label"], arrows are -->|"label"|, all subgraphs closed by end, ids unique -->
```mermaid
flowchart TD
    subgraph ClientLayer["Clients and test harness"]
        Client["API client"]
        Harness["Python harness"]
    end
    subgraph ReplicaLayer["FastAPI replicas"]
        ApiOne["api1 API and worker"]
        ApiTwo["api2 API and worker"]
    end
    subgraph LogicLayer["Application modules"]
        Allocator["Bounded allocation optimizer"]
        SagaWorker["Checkout and expiry worker"]
        MockPayment["Deterministic mock payment"]
    end
    subgraph DataLayer["Shared durable data"]
        Pg[("PostgreSQL 17")]
    end

    Client -->|"HTTP requests"| ApiOne
    Client -->|"HTTP requests"| ApiTwo
    Harness -->|"seed load and check"| ApiOne
    Harness -->|"seed load and check"| ApiTwo
    ApiOne -->|"reservation placement"| Allocator
    ApiTwo -->|"reservation placement"| Allocator
    ApiOne -->|"API transactions"| Pg
    ApiTwo -->|"API transactions"| Pg
    ApiOne -->|"runs background worker"| SagaWorker
    ApiTwo -->|"runs background worker"| SagaWorker
    SagaWorker -->|"charge or reconcile"| MockPayment
    SagaWorker -->|"persist order and stock state"| Pg
    MockPayment -->|"persist payment result"| Pg
```

The diagram shows shared application modules for readability. At runtime, each
replica has its own worker process task, while PostgreSQL is shared.

## Reservation and allocation transaction

`POST /reservations` claims or replays an idempotency key, reads aggregate
capacity from the shard rows for the requested SKUs, and asks the bounded
optimizer for a placement. It then locks and updates only the selected
`inventory_shards` rows. The reservation lines, reservation-to-shard mapping,
allocation explanation, counters, and idempotent response commit together. An
infeasible request records and returns `409 OUT_OF_STOCK`. Contended shard
updates are retried; a still-busy write returns a persisted `503
INVENTORY_BUSY`.

<!-- mermaid-checked: no \n, no em-dash/en-dash, no {} in labels, subgraphs are id["label"], arrows are -->|"label"|, all subgraphs closed by end, ids unique -->
```mermaid
flowchart LR
    rRequest["POST reservations"]
    rIdempotency["Claim or inspect idempotency key"]
    rReplay["Return original status and body"]
    rCapacity["Read aggregate online capacity from shards"]
    rOptimizer["Choose feasible nodes by shipment count then distance"]
    rLock["Lock selected counter shards"]
    rPersist["Write reservation, shard map, explanation, and response"]
    rCreated["Commit and return 201"]
    rRejected["Persist 409 OUT_OF_STOCK response"]

    rRequest -->|"begin request"| rIdempotency
    rIdempotency -->|"key already completed"| rReplay
    rIdempotency -->|"new key"| rCapacity
    rCapacity -->|"capacity per SKU and node"| rOptimizer
    rOptimizer -->|"placement found"| rLock
    rLock -->|"reserve capacity"| rPersist
    rOptimizer -->|"no feasible placement"| rRejected
    rPersist -->|"transaction commit"| rCreated
```

Each SKU/node position has 16 counter shards. Shard capacities sum to
`initial_qty - safety_stock`; each reservation records the shard quantities
that it holds so expiry, payment decline, and successful payment can update the
same rows. Aggregate online capacity is
`initial_qty - safety_stock - SUM(shard.reserved_qty + shard.sold_qty)`. The
allocation objective is lexicographic: minimize the number of used nodes, then
the sum of their distances. The default search budget is 100,000 states. If the
bound is reached after finding a feasible placement, the API returns that
placement with `optimizer.optimal=false`; otherwise a proven placement has
`optimal=true`.

The explanation is saved with each reservation and exposed through
`GET /reservations/{reservation_id}/explanation`. It reports the selected-node
set, per-node SKU quantities, distances, objective order, search bound status,
and which SKU demand would become infeasible within that selected set if a node
were removed.
`distance_km` is a scalar supplied for each node; the sample generator creates
repeatable estimates from its seed, and no live routing or customer-specific
distance service is involved.

## Checkout saga and recovery

`POST /checkout` changes an active reservation to `CHECKOUT_PENDING`, inserts
an order, and returns `201 Created`. A worker on either replica processes orders in
`CHECKOUT_PENDING` or `PAYMENT_UNKNOWN`. The mock payment result is stored once
per order ID. A timeout that makes the provider result temporarily unavailable
sets the order to `PAYMENT_UNKNOWN` but keeps the reservation held. A later
worker pass reads the same persisted result and completes the saga.

<!-- mermaid-checked: no \n, no em-dash/en-dash, no {} in labels, subgraphs are id["label"], arrows are -->|"label"|, all subgraphs closed by end, ids unique -->
```mermaid
flowchart TD
    sCheckout["POST checkout"]
    sPending["Persist CHECKOUT_PENDING order and reservation"]
    sWorker["Replica worker reads pending or unknown orders"]
    sPayment["Read or persist mock payment by order ID"]
    sUnknown["PAYMENT_UNKNOWN keeps stock reserved"]
    sRetry["Later worker pass reconciles payment"]
    sConfirmed["CONFIRMED writes fulfilment and moves reserved to sold"]
    sDeclined["PAYMENT_DECLINED releases reserved quantities"]
    sDb[("PostgreSQL")]

    sCheckout -->|"active reservation"| sPending
    sPending -->|"commit durable saga state"| sDb
    sDb -->|"resume after restart"| sWorker
    sWorker -->|"charge or reconcile"| sPayment
    sPayment -->|"timed out and result not visible"| sUnknown
    sUnknown -->|"keep reservation held"| sDb
    sUnknown -->|"next worker pass"| sRetry
    sRetry -->|"query persisted result"| sPayment
    sPayment -->|"charged"| sConfirmed
    sPayment -->|"declined"| sDeclined
    sRetry -->|"later charge"| sConfirmed
    sRetry -->|"later decline"| sDeclined
    sConfirmed -->|"commit fulfilment and stock transition"| sDb
    sDeclined -->|"commit release and order state"| sDb
```

The worker calls the mock payment handler before locking the order for its
status transition. It then locks and rechecks the order before changing stock,
so concurrent workers cannot apply a terminal transition twice. If a process
stops after the payment result is persisted but before the order transition
commits, a worker after restart reuses the order-keyed payment result and
continues from the durable order and reservation lines.

## Data model and invariants

| Table or view | Responsibility |
|---|---|
| `nodes` | Node identifiers and distance values |
| `inventory` | Initial quantity and safety-stock floor |
| `inventory_shards` | Sixteen capacity/reserved/sold counter shards per position |
| `inventory_positions` | Aggregate physical and online availability view |
| `reservations` | Hold status, five-minute expiry, and persisted explanation |
| `reservation_lines` | SKU, node, and quantity held by a reservation |
| `reservation_shards` | Shard quantities held by each active reservation |
| `orders` | Checkout saga status and reservation relationship |
| `order_fulfilment` | Final SKU/node allocations for confirmed orders |
| `mock_payments` | Idempotent mock outcome and reconciliation visibility time |
| `idempotency_keys` | Operation, original HTTP status, and response body |

For each inventory position:

```text
physical_available = initial_qty - reserved_qty - sold_qty
online_available = physical_available - safety_stock
sold_qty + reserved_qty + physical_available = initial_qty
```

For each inventory position, the shard capacities sum to
`initial_qty - safety_stock`; each shard enforces
`reserved_qty + sold_qty <= capacity_qty`. The API inventory view aggregates
the shard counters and exposes physical availability at or above safety stock.
Reservation and checkout writes use transactions so shard mappings, counters,
lifecycle status, fulfilment, and persisted response move together.

## Concurrency and failure handling

- **Reservation race:** reservation does not lock or update a global inventory
  row. It locks selected counter shards with `FOR UPDATE SKIP LOCKED`, retries
  brief contention, and commits the shard updates with reservation mappings.
  Concurrent hot-SKU requests can use different shards; the final available
  capacity cannot be reserved twice.
- **Safety-stock protection:** shard capacity is initialized to each position's
  initial quantity minus its safety stock. The allocator and database updates
  can consume only that partitioned online capacity.
- **Idempotent replay:** a primary key on the idempotency key prevents duplicate
  writes. Replays of the same operation return the stored status and body;
  using the key for a different operation is rejected.
- **Two workers select one order:** payment simulation is idempotent by order
  ID. Each worker locks and rechecks the order before applying a terminal
  update, so only one transaction consumes or releases its reservation.
- **Hold expiry:** workers lock expired `HELD` reservations with
  `SKIP LOCKED`; releasing counters and changing the reservation status happen
  in the same transaction.
- **Payment timeout:** keep stock reserved and reconcile. A transport timeout
  is not treated as a decline.
- **Process restart:** pending orders, reservation lines, and payment outcomes
  are durable in PostgreSQL, so either replica can resume the saga.
- **Database unavailable:** writes fail explicitly; there is no in-memory
  fallback or success-shaped response.
- **Concurrent schema startup:** replicas take a PostgreSQL transaction-scoped
  advisory lock while applying idempotent schema setup and validating shard
  conservation.

## Allocation strategy and limits

The bounded branch-and-bound optimizer searches node subsets. A greedy
feasible set seeds its upper bound; capacity suffixes and per-SKU lower bounds
prune the search. It returns the best feasible result found and reports
`optimal=false` if the state budget was exhausted. A feasible but bounded
result may not be globally optimal for an unusually large or adversarial node
set.

The allocation benchmark treats a tie with greedy as a failure; the current
deterministic fixture set must show a strictly lower optimized split rate. The
`harness/hot_sku_benchmark.py` script measures counter-write throughput for a
single-row baseline and the 16-shard design on the local PostgreSQL instance.
Its result is environment-specific and should be reported with the request
count and worker count. A local 10,000-write, 32-worker run measured 494.3
single-row writes/second and 581.0 sharded writes/second, a 17.5% gain; this is
a counter microbenchmark, not an end-to-end checkout throughput result.

The load harness distributes 5,000 one-SKU checkout attempts across 50 SKUs,
can kill and restart one Compose API replica mid-run, replays 500 checkout
idempotency keys, and waits up to six minutes for reservations to clear. Its
invariant checker validates position conservation, shard totals, active
reservation mappings, safety-stock floors, and confirmed fulfilment against
the reserved lines. The generator can model five warehouses and 200 stores.

## Deliberate scope

The local payment adapter shares PostgreSQL and does not model network
partitions to an independently operated payment service. The project also
does not implement post-confirmation cancellation or refunds, replenishment,
customer-specific distance matrices, or warehouse cut-off rules. A real
payment integration would need its own provider adapter and reconciliation
policy while preserving the persisted order and inventory invariants.
