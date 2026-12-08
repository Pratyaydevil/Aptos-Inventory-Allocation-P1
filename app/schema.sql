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

CREATE TABLE IF NOT EXISTS inventory_shards (
    sku TEXT NOT NULL,
    node_id TEXT NOT NULL,
    shard_id SMALLINT NOT NULL CHECK (shard_id >= 0 AND shard_id < 16),
    capacity_qty INTEGER NOT NULL CHECK (capacity_qty >= 0),
    reserved_qty INTEGER NOT NULL DEFAULT 0 CHECK (reserved_qty >= 0),
    sold_qty INTEGER NOT NULL DEFAULT 0 CHECK (sold_qty >= 0),
    PRIMARY KEY (sku, node_id, shard_id),
    FOREIGN KEY (sku, node_id) REFERENCES inventory(sku, node_id) ON DELETE CASCADE,
    CHECK (reserved_qty + sold_qty <= capacity_qty)
);

CREATE TABLE IF NOT EXISTS reservations (
    id UUID PRIMARY KEY,
    status TEXT NOT NULL CHECK (
        status IN ('HELD', 'CHECKOUT_PENDING', 'CONSUMED', 'RELEASED', 'EXPIRED')
    ),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    allocation_explanation JSONB
);

ALTER TABLE reservations
    ADD COLUMN IF NOT EXISTS allocation_explanation JSONB;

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

CREATE TABLE IF NOT EXISTS reservation_shards (
    reservation_id UUID NOT NULL,
    sku TEXT NOT NULL,
    node_id TEXT NOT NULL,
    shard_id SMALLINT NOT NULL,
    quantity INTEGER NOT NULL CHECK (quantity > 0),
    PRIMARY KEY (reservation_id, sku, node_id, shard_id),
    FOREIGN KEY (reservation_id, sku, node_id)
        REFERENCES reservation_lines(reservation_id, sku, node_id) ON DELETE CASCADE,
    FOREIGN KEY (sku, node_id, shard_id)
        REFERENCES inventory_shards(sku, node_id, shard_id)
);

CREATE INDEX IF NOT EXISTS reservation_shards_position_idx
    ON reservation_shards (sku, node_id, shard_id);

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

INSERT INTO inventory_shards
    (sku, node_id, shard_id, capacity_qty, reserved_qty, sold_qty)
SELECT
    i.sku,
    i.node_id,
    shard_id,
    (i.initial_qty - i.safety_stock - i.reserved_qty - i.sold_qty) / 16
        + CASE
            WHEN shard_id < (i.initial_qty - i.safety_stock - i.reserved_qty - i.sold_qty) % 16
                THEN 1 ELSE 0
          END
        + CASE WHEN shard_id = 0 THEN i.reserved_qty + i.sold_qty ELSE 0 END,
    CASE WHEN shard_id = 0 THEN i.reserved_qty ELSE 0 END,
    CASE WHEN shard_id = 0 THEN i.sold_qty ELSE 0 END
FROM inventory AS i
CROSS JOIN generate_series(0, 15) AS shard_id
ON CONFLICT (sku, node_id, shard_id) DO NOTHING;

INSERT INTO reservation_shards
    (reservation_id, sku, node_id, shard_id, quantity)
SELECT rl.reservation_id, rl.sku, rl.node_id, 0, rl.quantity
FROM reservation_lines AS rl
JOIN reservations AS r ON r.id = rl.reservation_id
WHERE r.status IN ('HELD', 'CHECKOUT_PENDING')
ON CONFLICT (reservation_id, sku, node_id, shard_id) DO NOTHING;

UPDATE inventory
SET reserved_qty = 0, sold_qty = 0
WHERE reserved_qty <> 0 OR sold_qty <> 0;

CREATE OR REPLACE VIEW inventory_positions AS
SELECT
    i.sku,
    i.node_id,
    i.initial_qty,
    COALESCE(SUM(s.reserved_qty), 0)::INTEGER AS reserved_qty,
    COALESCE(SUM(s.sold_qty), 0)::INTEGER AS sold_qty,
    i.initial_qty - COALESCE(SUM(s.reserved_qty + s.sold_qty), 0)::INTEGER
        AS physical_available,
    i.initial_qty - i.safety_stock
        - COALESCE(SUM(s.reserved_qty + s.sold_qty), 0)::INTEGER
        AS online_available,
    i.safety_stock
FROM inventory AS i
LEFT JOIN inventory_shards AS s
    ON s.sku = i.sku AND s.node_id = i.node_id
GROUP BY i.sku, i.node_id, i.initial_qty, i.safety_stock;
