# P1 design: reservation and fulfilment

## Hard core and component flow

The hard core is **cross-replica stock conservation while a payment has an ambiguous outcome**. PostgreSQL is the authority for inventory, holds, idempotency, orders, and saga state. Both stateless FastAPI replicas use that same database. A hold transaction locks only the inventory rows for the requested SKUs, in stable `(sku, node_id)` order; it computes a capacity-safe hold placement from each row's online capacity and increments the exact reserved counters before commit. The resulting order fulfilment rows are written only after payment succeeds. No process-local lock participates in correctness.

```text
Client ── POST /reservations, /checkout ──> API replica 1 or 2
                                                │
                                                ├── row-locked inventory + reservations
                                                ├── durable idempotency responses
                                                └── orders / reservation lines
                                                      │
                    worker on either replica ────────┤
                                                      ├── mock payment provider record
                                                      └── resume/reconcile saga
                         all durable state ─────────> PostgreSQL
```

The mock payment's provider record is committed independently and keyed by order ID. A retry of a charge therefore cannot charge twice. A simulated timeout returns `PAYMENT_UNKNOWN`, keeps the hold, and exposes the provider outcome after a short reconciliation delay. A decline releases held quantities; a charge atomically converts reserved quantities to sold quantities and confirms the order. The worker performs payment/provider I/O outside the order-row lock, then locks the order only while applying a terminal or reconciliation transition. This avoids a foreign-key insert waiting on a worker-held order lock. A process killed after provider success leaves the durable order pending, and another worker repeats the idempotent provider query and completes the stock transition.

## Data and invariants

`inventory(sku,node)` stores initial, reserved, sold, and safety counts. Physical availability is `initial - reserved - sold`; online capacity additionally subtracts safety stock. The database check prevents `reserved + sold + safety > initial`. For every position, `sold + reserved + physical_available = initial`, and physical availability never falls below safety stock.

`reservations` owns expiry and lifecycle state; `reservation_lines` records the exact node/SKU quantities held and to release or consume. `order_fulfilment` records the final node allocation only after payment succeeds. `orders` and `mock_payments` persist saga and provider state. `idempotency_keys` binds a key to operation, status code, and response. A concurrent duplicate blocks on the unique key and then reads the committed response; reusing a key for another operation is rejected.

## Allocation and consistency

For each cart, a bounded branch-and-bound search selects a feasible subset of nodes. The objective is lexicographic: minimum active nodes (shipments), then minimum sum of selected-node distances. A greedy feasible set seeds the upper bound; capacity suffixes and a per-SKU lower bound prune the search. The default budget is 100,000 search states. If exhausted, the best feasible set is returned with `optimizer.optimal=false`; infeasible demand returns `409 OUT_OF_STOCK`. The remaining risk is that a bounded result can be feasible but not globally optimal on an adversarial large node set.

Isolation is based on PostgreSQL row locks and atomic transactions, not a global inventory lock. Concurrent requests for disjoint SKU/node rows can proceed independently. Requests touching shared rows serialize only on those rows. The consistent SKU/node lock ordering avoids deadlocks among hold transactions.

## Failure modes and deliberate scope

* **API dies before hold commit:** transaction rolls back; replay may safely create the hold.
* **API dies after checkout commit:** the order is durable and a replica worker resumes it.
* **Payment timeout:** retain stock and reconcile; never infer decline from transport failure.
* **Decline:** release each persisted reservation line exactly once in the same transaction that marks the reservation released.
* **Abandoned cart:** both replicas run an expiry worker; row locking prevents double release.
* **Database unavailable:** writes fail explicitly; no in-memory fallback or success response.

Deliberately left out: real payment integration, cancellation/refunds after confirmed orders, stock replenishment, customer-specific distances, warehouse cut-off rules, and a sophisticated solver for very large node sets. The mock provider shares PostgreSQL for deterministic local recovery testing, rather than pretending to model an independent payment network.
