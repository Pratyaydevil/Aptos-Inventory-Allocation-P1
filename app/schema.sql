CREATE TABLE IF NOT EXISTS nodes (
    id TEXT PRIMARY KEY,
    distance_km DOUBLE PRECISION NOT NULL CHECK (distance_km >= 0)
);

CREATE TABLE IF NOT EXISTS inventory (
    sku TEXT NOT NULL,
    node_id TEXT NOT NULL REFERENCES nodes(id),
    initial_qty INTEGER NOT NULL CHECK (initial_qty >= 0),
    reserved_qty INTEGER NOT NULL DEFAULT 0 CHECK (reserved_qty >= 0),
    sold_qty INTEGER NOT NULL DEFAULT 0 CHECK (sold_qty >= 0),
    safety_stock INTEGER NOT NULL DEFAULT 0 CHECK (safety_stock >= 0),
    PRIMARY KEY (sku, node_id),
    CHECK (reserved_qty + sold_qty + safety_stock <= initial_qty)
);

CREATE TABLE IF NOT EXISTS reservations (
    id UUID PRIMARY KEY,
    status TEXT NOT NULL CHECK (
        status IN ('HELD', 'CHECKOUT_PENDING', 'CONSUMED', 'RELEASED', 'EXPIRED')
    ),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL
);

CREATE INDEX IF NOT EXISTS reservations_expiry_idx
    ON reservations (expires_at) WHERE status = 'HELD';

CREATE TABLE IF NOT EXISTS reservation_lines (
    reservation_id UUID NOT NULL REFERENCES reservations(id),
    sku TEXT NOT NULL,
    node_id TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (reservation_id, sku, node_id),
    FOREIGN KEY (sku, node_id) REFERENCES inventory(sku, node_id)
);

CREATE TABLE IF NOT EXISTS orders (
    id UUID PRIMARY KEY,
    reservation_id UUID NOT NULL UNIQUE REFERENCES reservations(id),
    status TEXT NOT NULL CHECK (
        status IN (
            'CHECKOUT_PENDING', 'PAYMENT_UNKNOWN', 'PAYMENT_DECLINED', 'CONFIRMED'
        )
    ),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS order_fulfilment (
    order_id UUID NOT NULL REFERENCES orders(id),
    sku TEXT NOT NULL,
    node_id TEXT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (order_id, sku, node_id),
    FOREIGN KEY (sku, node_id) REFERENCES inventory(sku, node_id)
);

CREATE INDEX IF NOT EXISTS orders_work_idx
    ON orders (created_at) WHERE status IN ('CHECKOUT_PENDING', 'PAYMENT_UNKNOWN');

CREATE TABLE IF NOT EXISTS idempotency_keys (
    key TEXT PRIMARY KEY,
    operation TEXT NOT NULL,
    status_code INTEGER NOT NULL,
    response JSONB NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS mock_payments (
    order_id UUID PRIMARY KEY REFERENCES orders(id),
    outcome TEXT NOT NULL CHECK (outcome IN ('CHARGED', 'DECLINED')),
    timed_out BOOLEAN NOT NULL,
    visible_after TIMESTAMPTZ NOT NULL,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE OR REPLACE VIEW inventory_positions AS
SELECT
    sku,
    node_id,
    initial_qty,
    reserved_qty,
    sold_qty,
    initial_qty - reserved_qty - sold_qty AS physical_available,
    initial_qty - reserved_qty - sold_qty - safety_stock AS online_available,
    safety_stock
FROM inventory;
