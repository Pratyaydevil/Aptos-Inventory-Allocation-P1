# Architecture Diagram

P1 is a Python inventory allocation and reservation API deployed as two
stateless FastAPI replicas over a shared PostgreSQL database. The diagrams show
the runtime topology and the main application-module relationships.

## Application Architecture

<!-- mermaid-checked: no \n, no em-dash/en-dash, no {} in labels, subgraphs are id["label"], arrows are -->|"label"|, all subgraphs closed by end, ids unique -->
```mermaid
flowchart TD
    subgraph ClientLayer["Clients and test harness"]
        Client["API client"]
        Harness["Python harness"]
    end
    subgraph ReplicaLayer["FastAPI replicas"]
        ApiOne["Replica 1 with API and worker"]
        ApiTwo["Replica 2 with API and worker"]
    end
    subgraph LogicLayer["Application modules"]
        Allocator["Allocation optimizer"]
        StockShards["Sharded stock counters"]
        Explanation["Allocation explanation"]
        Saga["Saga and expiry processing"]
        MockPayment["Deterministic mock payment"]
    end
    subgraph DataLayer["Shared durable data"]
        Postgres[("PostgreSQL 17")]
    end

    Client -->|"HTTP requests"| ApiOne
    Client -->|"HTTP requests"| ApiTwo
    Harness -->|"load and checks"| ApiOne
    Harness -->|"load and checks"| ApiTwo
    ApiOne -->|"reservation placement"| Allocator
    ApiTwo -->|"reservation placement"| Allocator
    ApiOne -->|"lock capacity shards"| StockShards
    ApiTwo -->|"lock capacity shards"| StockShards
    ApiOne -->|"persist rationale"| Explanation
    ApiTwo -->|"persist rationale"| Explanation
    ApiOne -->|"API transactions"| Postgres
    ApiTwo -->|"API transactions"| Postgres
    ApiOne -->|"background tasks"| Saga
    ApiTwo -->|"background tasks"| Saga
    Saga -->|"charge or reconcile"| MockPayment
    StockShards -->|"shard transactions"| Postgres
    Explanation -->|"saved with reservation"| Postgres
    Saga -->|"save order and stock state"| Postgres
    MockPayment -->|"persist payment result"| Postgres
```

### Technology Stack Summary

| Layer | Technology | Version | Purpose |
|---|---|---|---|
| Runtime | Python | 3.12 | API, background workers, and local harness |
| HTTP API | FastAPI | 0.115.12 | REST endpoints and application lifecycle |
| Request validation | Pydantic | 2.11.3 | Validate request models |
| Database access | Psycopg | 3.2.6 | PostgreSQL connections and transactions |
| Persistence | PostgreSQL | 17 | Shared durable inventory and saga state |
| Containers | Docker Compose | v2 | Run the database and two API replicas |
| Tests | pytest and HTTPX | 8.3.5 / 0.28.1 | Unit and API integration tests |

### Data Storage & External Services

PostgreSQL stores nodes, 16 counter shards per SKU/node, active reservation to
shard mappings, persisted allocation explanations, orders, fulfilment,
idempotency responses, and mock payment outcomes. The payment adapter is
deterministic application code whose provider result is persisted in the same
database; this project does not call an external payment service. There is no
cache or message broker.

### Key Architectural Decisions

- PostgreSQL transactions lock selected stock shards rather than one global
  inventory row; correctness does not rely on process-local locks.
- Each replica starts a background worker for checkout reconciliation and hold
  expiry. Persisted order and payment state lets a worker resume after restart.
- The allocation optimizer uses bounded branch and bound with a 100,000-state
  limit; it returns whether optimality was proven, and reservation-specific
  rationale is available through an explanation endpoint.

## Component Relationships

<!-- mermaid-checked: no \n, no em-dash/en-dash, no {} in labels, subgraphs are id["label"], arrows are -->|"label"|, all subgraphs closed by end, ids unique -->
```mermaid
flowchart LR
    subgraph ApiLayer["API layer"]
        cMain["app.main FastAPI routes"]
        cIdempotency["Idempotency response handling"]
    end
    subgraph BusinessLayer["Application logic"]
        cAllocation["app.allocation optimizer"]
        cStock["app.stock shard counters"]
        cExplanation["app.explanations rationale"]
        cWorker["app.worker saga and expiry"]
        cPayments["app.payments mock adapter"]
    end
    subgraph PersistenceLayer["Data access"]
        cDb["app.db Psycopg helper"]
        cPostgres[("PostgreSQL schema")]
    end

    cMain -->|"requests placement"| cAllocation
    cMain -->|"reserves capacity shards"| cStock
    cMain -->|"builds and reads rationale"| cExplanation
    cMain -->|"stores replay result"| cIdempotency
    cMain -->|"starts during lifespan"| cWorker
    cMain -->|"reads and writes state"| cDb
    cIdempotency -->|"uses transactions"| cDb
    cWorker -->|"loads and updates orders"| cDb
    cWorker -->|"releases or consumes shard maps"| cStock
    cWorker -->|"charges or reconciles"| cPayments
    cPayments -->|"stores provider state"| cDb
    cDb -->|"SQL transactions"| cPostgres
```

### Component Inventory

| Component | Layer | Type | Responsibility |
|---|---|---|---|
| `app.main` | API | FastAPI application | Validates requests, exposes inventory and checkout endpoints, and starts the worker lifecycle |
| `app.allocation` | Application logic | Bounded optimizer | Chooses feasible node assignments, minimizing shipments and then distance |
| `app.stock` | Application logic | Counter-shard helper | Distributes online capacity and atomically reserves shard rows |
| `app.explanations` | Application logic | Explanation builder | Persists why the optimizer selected each fulfilment node |
| `app.worker` | Application logic | Background worker | Expires holds and advances pending or unknown checkout sagas |
| `app.payments` | Application logic | Mock payment adapter | Produces deterministic outcomes and reconciles timed-out payment results |
| `app.db` | Data access | Connection helper | Reads `DATABASE_URL` and provides PostgreSQL connections |
| `app/schema.sql` | Persistence | Schema and view definitions | Defines inventory shards, reservation mappings, orders, fulfilment, payment, and idempotency tables |
| `harness/` | Validation | Local test tools | Generates datasets, runs replica-failure and replay tests, checks invariants, and benchmarks allocation and counter throughput |
