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

`POST /reservations` claims or replays an idempotency key, locks the inventory
positions for the requested SKUs, computes online capacity after safety stock,
and asks the bounded optimizer for a placement. A successful placement,
reservation lines, reserved counters, and response are committed together.
An infeasible request records and returns `409 OUT_OF_STOCK`.

<!-- mermaid-checked: no \n, no em-dash/en-dash, no {} in labels, subgraphs are id["label"], arrows are -->|"label"|, all subgraphs closed by end, ids unique -->
```mermaid
flowchart LR
    rRequest["POST reservations"]
    rIdempotency["Claim or inspect idempotency key"]
    rReplay["Return original status and body"]
    rLock["Lock requested SKU and node rows"]
    rCapacity["Compute online capacity after safety stock"]
    rOptimizer["Choose feasible nodes by shipment count then distance"]
    rPersist["Write reservation, lines, counters, and response"]
    rCreated["Commit and return 201"]
    rRejected["Persist 409 OUT_OF_STOCK response"]

    rRequest -->|"begin request"| rIdempotency
    rIdempotency -->|"key already completed"| rReplay
    rIdempotency -->|"new key"| rLock
    rLock -->|"read locked counters"| rCapacity
    rCapacity -->|"capacity per SKU and node"| rOptimizer
    rOptimizer -->|"placement found"| rPersist
    rOptimizer -->|"no feasible placement"| rRejected
    rPersist -->|"transaction commit"| rCreated
```

The online capacity of an inventory position is
`initial_qty - sold_qty - reserved_qty - safety_stock`. The allocation
objective is lexicographic: minimize the number of used nodes, then the sum of
their distances. The default search budget is 100,000 states. If the bound is
reached after finding a feasible placement, the API returns that placement with
`optimizer.optimal=false`; otherwise a proven placement has `optimal=true`.

## Checkout saga and recovery

`POST /checkout` changes an active reservation to `CHECKOUT_PENDING`, inserts
an order, and returns `202`. A worker on either replica processes orders in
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
| `inventory` | Initial, reserved, sold, and safety-stock counters |
| `inventory_positions` | Physical and online availability view |
| `reservations` | Hold status and five-minute expiry |
| `reservation_lines` | SKU, node, and quantity held by a reservation |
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

The database check constraint enforces
`reserved_qty + sold_qty + safety_stock <= initial_qty`. This keeps physical
availability at or above safety stock and online availability nonnegative.
Reservation and checkout writes use transactions so the counters, lifecycle
status, and persisted response move together.

## Concurrency and failure handling

- **Reservation race:** matching inventory rows are selected `FOR UPDATE`,
  ordered by SKU and node. Requests with overlapping locked row sets serialize;
  requests with disjoint locked row sets can proceed independently.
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

## Allocation strategy and limits

The bounded branch-and-bound optimizer searches node subsets. A greedy
feasible set seeds its upper bound; capacity suffixes and per-SKU lower bounds
prune the search. It returns the best feasible result found and reports
`optimal=false` if the state budget was exhausted. A feasible but bounded
result may not be globally optimal for an unusually large or adversarial node
set.

The load harness uses one-SKU baskets by default. Its invariant checker
validates stock conservation and safety-stock floors; allocation benchmarks
compare the optimizer with nearest-node-per-line greedy allocation.

## Deliberate scope

The local payment adapter shares PostgreSQL and does not model network
partitions to an independently operated payment service. The project also
does not implement post-confirmation cancellation or refunds, replenishment,
customer-specific distance matrices, or warehouse cut-off rules. A real
payment integration would need its own provider adapter and reconciliation
policy while preserving the persisted order and inventory invariants.
