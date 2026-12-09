# P1 Manual Testing Guide
### Commands for the worked-example checks
Copy-paste procedures for the worked examples and Definition-of-done checks.

Use two terminals throughout:

- **Terminal 1** is for Docker Compose. Start the required services there and
  leave them running; use it for Docker output and logs.
- **Terminal 2** is for every test below. Open a Bash shell at the repository
  root and run all test commands and code blocks there, including commands that
  call `docker compose exec`, `kill`, `up`, or `down`. Do not run tests in the
  terminal where Docker Compose is running.

This separation applies to every test in this guide.

### Run the automated reservation and checkout checks

This runs the API idempotency checks, the last-unit race across both replicas,
checkout replay/saga checks, and the five-minute expiry test. The expiry test
takes a little over five minutes. Run the declined-payment Bash check below as
well to ensure a decline was observed and its reservation was released.

```bash
set -euo pipefail
export DATABASE_URL="${DATABASE_URL:-postgresql://aptos:aptos@localhost:5432/inventory}"

# Verify inventory seeding replays the original write result with the same key.
RUN_ID="$(date +%s)-$$-$RANDOM"
SEED_BODY="{\"nodes\":[{\"node_id\":\"idem-node-$RUN_ID\",\"distance_km\":1}],\"stock\":[{\"sku\":\"idem-sku-$RUN_ID\",\"node_id\":\"idem-node-$RUN_ID\",\"quantity\":2}]}"
SEED_FIRST="$(curl -fsS -X POST http://localhost:8001/inventory \
  -H "Idempotency-Key: inventory-$RUN_ID" \
  -H 'Content-Type: application/json' \
  -d "$SEED_BODY")"
SEED_REPLAY="$(curl -fsS -X POST http://localhost:8002/inventory \
  -H "Idempotency-Key: inventory-$RUN_ID" \
  -H 'Content-Type: application/json' \
  -d "$SEED_BODY")"
python -c 'import json,sys; assert json.loads(sys.argv[1]) == json.loads(sys.argv[2])' \
  "$SEED_FIRST" "$SEED_REPLAY"
echo "PASS: POST /inventory idempotency replay"

# These tests cover reservation replay, checkout replay, the two-replica race,
# and automatic expiry. The expiry test takes a little over five minutes.
python -m pytest -q \
  tests/test_inventory_api.py \
  tests/test_postgres_concurrency.py::test_last_unit_race_across_two_replicas \
  tests/test_postgres_concurrency.py::test_in_flight_idempotency_replay_returns_one_reservation \
  tests/test_checkout_api.py \
  tests/test_reservation_expiry_api.py
```

### Manually observe hold and expiry

With Docker Compose running in Terminal 1, paste this whole block into Terminal
2's Bash shell.
It creates a unique SKU with 10 units, reserves 3, displays inventory
immediately, waits 305 seconds, and displays inventory again. The API response
from the reservation includes `expires_in_seconds: 300`.

```bash
RUN_ID="$(date +%s)-$$"
API_URL="http://localhost:8001"
NODE_ID="manual-expiry-node-$RUN_ID"
SKU="manual-expiry-sku-$RUN_ID"

# Seed 10 units at one node.
curl -fsS -X POST "$API_URL/inventory" \
  -H "Idempotency-Key: seed-$RUN_ID" \
  -H "Content-Type: application/json" \
  -d "{\"nodes\":[{\"node_id\":\"$NODE_ID\",\"distance_km\":1}],\"stock\":[{\"sku\":\"$SKU\",\"node_id\":\"$NODE_ID\",\"quantity\":10}]}"

# Reserve 3 units; the hold expires automatically after five minutes.
curl -fsS -X POST "$API_URL/reservations" \
  -H "Idempotency-Key: hold-$RUN_ID" \
  -H "Content-Type: application/json" \
  -d "{\"lines\":[{\"sku\":\"$SKU\",\"quantity\":3}]}"

# Print this SKU's current online availability and reserved quantity.
show_position() {
  curl -fsS "$API_URL/inventory" |
    python -c 'import json,sys; sku=sys.argv[1]; row=next(r for r in json.load(sys.stdin) if r["sku"] == sku); print("online_available={} reserved_qty={}".format(row["online_available"], row["reserved_qty"]))' "$SKU"
}

show_position
# Expected immediately: online_available=7 reserved_qty=3

sleep 305
show_position
# Expected after expiry: online_available=10 reserved_qty=0
```

The sleep is slightly longer than the 300-second hold to allow the background
worker to process the expiry. Terminal 2 prints the first inventory values
immediately; it prints the second values after the wait and final GET request.





### Manually show the last-unit race result

With both API replicas running in Terminal 1, paste this block into Terminal
2's Bash shell at the repository root. It creates a unique SKU with one unit,
sends concurrent reservation requests to both replicas, prints both HTTP
responses, and verifies that exactly one request succeeds and the other returns
`OUT_OF_STOCK`.

```bash
set -euo pipefail

RUN_ID="$(date +%s)-$$-$RANDOM"
SKU="race-$RUN_ID"
NODE="node-$RUN_ID"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# Seed exactly one unit.
SEED_STATUS="$(curl -sS -o "$TMP/seed.json" -w '%{http_code}' \
  -X POST http://localhost:8001/inventory \
  -H "Idempotency-Key: seed-$RUN_ID" \
  -H 'Content-Type: application/json' \
  -d "{\"nodes\":[{\"node_id\":\"$NODE\",\"distance_km\":1}],\"stock\":[{\"sku\":\"$SKU\",\"node_id\":\"$NODE\",\"quantity\":1}] }")"

[[ "$SEED_STATUS" == "201" ]] || {
  echo "Seeding failed: HTTP $SEED_STATUS"
  cat "$TMP/seed.json"
  exit 1
}

# Send both reservation requests concurrently, one to each replica.
curl -sS -o "$TMP/r1.json" -w '%{http_code}' \
  -X POST http://localhost:8001/reservations \
  -H "Idempotency-Key: shopper-1-$RUN_ID" \
  -H 'Content-Type: application/json' \
  -d "{\"lines\":[{\"sku\":\"$SKU\",\"quantity\":1}]}" > "$TMP/r1.status" &
PID1=$!

curl -sS -o "$TMP/r2.json" -w '%{http_code}' \
  -X POST http://localhost:8002/reservations \
  -H "Idempotency-Key: shopper-2-$RUN_ID" \
  -H 'Content-Type: application/json' \
  -d "{\"lines\":[{\"sku\":\"$SKU\",\"quantity\":1}]}" > "$TMP/r2.status" &
PID2=$!

wait "$PID1"
wait "$PID2"

STATUS1="$(cat "$TMP/r1.status")"
STATUS2="$(cat "$TMP/r2.status")"

printf 'Replica 1: HTTP %s ' "$STATUS1"; cat "$TMP/r1.json"; echo
printf 'Replica 2: HTTP %s ' "$STATUS2"; cat "$TMP/r2.json"; echo

if ! { [[ "$STATUS1" == "201" && "$STATUS2" == "409" ]] ||
       [[ "$STATUS1" == "409" && "$STATUS2" == "201" ]]; }; then
  echo "FAIL: expected exactly one 201 and one 409"
  exit 1
fi

# Confirm the rejected response and verify stock was not oversold.
REJECTED_BODY="$TMP/r1.json"
[[ "$STATUS1" == "409" ]] || REJECTED_BODY="$TMP/r2.json"
python -c 'import json,sys; assert json.load(open(sys.argv[1]))["detail"]["code"] == "OUT_OF_STOCK"' "$REJECTED_BODY"

curl -fsS http://localhost:8001/inventory |
  python -c 'import json,sys; sku=sys.argv[1]; r=next(x for x in json.load(sys.stdin) if x["sku"] == sku); print("reserved_qty={} sold_qty={} physical_available={}".format(r["reserved_qty"], r["sold_qty"], r["physical_available"])); assert r["reserved_qty"] == 1 and r["sold_qty"] == 0 and r["physical_available"] == 0' \
  "$SKU"

echo "PASS: exactly one reservation succeeded; no oversell."
```

Expected: one response is `HTTP 201`, the other is `HTTP 409` with
`OUT_OF_STOCK`, and inventory reports `reserved_qty=1 sold_qty=0
physical_available=0`. Checkout is asynchronous; `sold_qty` becomes 1 only
after a successful payment is confirmed.

### Manually verify a declined payment

With both API replicas running in Terminal 1, run this block in Terminal 2.
Keep `docker compose logs` in Terminal 1. The mock payment outcome is
deterministic for each generated order ID, so the script tries up to 40 orders
until one is declined. It prints each order's result and verifies that the
declined order has a released reservation, no fulfilment, and the same inventory
counters as before its reservation.

```bash
set -euo pipefail

API="http://localhost:8001"
RUN_ID="$(date +%s)-$$-$RANDOM"
SKU="decline-test-$RUN_ID"
NODE="decline-node-$RUN_ID"
MAX_ATTEMPTS=40
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# Seed a unique SKU with enough stock for retries.
SEED_HTTP="$(curl -sS -o "$TMP/seed.json" -w '%{http_code}' \
  -X POST "$API/inventory" \
  -H "Idempotency-Key: seed-$RUN_ID" \
  -H 'Content-Type: application/json' \
  -d "{\"nodes\":[{\"node_id\":\"$NODE\",\"distance_km\":1}],\"stock\":[{\"sku\":\"$SKU\",\"node_id\":\"$NODE\",\"quantity\":100}]}")"

[[ "$SEED_HTTP" == "201" ]] || {
  echo "Seed failed: HTTP $SEED_HTTP"
  cat "$TMP/seed.json"
  exit 1
}
echo "Seeded $SKU with 100 units."

# Snapshot initial, reserved, sold, and physically available quantities.
position() {
  curl -fsS "$API/inventory" |
    python -c 'import json,sys; sku=sys.argv[1]; r=next(x for x in json.load(sys.stdin) if x["sku"] == sku); print("{} {} {} {}".format(r["initial_qty"], r["reserved_qty"], r["sold_qty"], r["physical_available"]))' \
      "$SKU"
}

for ((attempt = 1; attempt <= MAX_ATTEMPTS; attempt++)); do
  BEFORE="$(position)"

  HOLD_HTTP="$(curl -sS -o "$TMP/hold.json" -w '%{http_code}' \
    -X POST "$API/reservations" \
    -H "Idempotency-Key: hold-$RUN_ID-$attempt" \
    -H 'Content-Type: application/json' \
    -d "{\"lines\":[{\"sku\":\"$SKU\",\"quantity\":1}]}")"

  [[ "$HOLD_HTTP" == "201" ]] || {
    echo "Reservation failed: HTTP $HOLD_HTTP"
    cat "$TMP/hold.json"
    exit 1
  }

  RESERVATION_ID="$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["reservation_id"])' "$TMP/hold.json")"
  echo "Attempt $attempt: reservation HTTP 201; reservation_id=$RESERVATION_ID"

  CHECKOUT_HTTP="$(curl -sS -o "$TMP/checkout.json" -w '%{http_code}' \
    -X POST "$API/checkout" \
    -H "Idempotency-Key: checkout-$RUN_ID-$attempt" \
    -H 'Content-Type: application/json' \
    -d "{\"reservation_id\":\"$RESERVATION_ID\"}")"

  [[ "$CHECKOUT_HTTP" == "201" ]] || {
    echo "Checkout failed: HTTP $CHECKOUT_HTTP"
    cat "$TMP/checkout.json"
    exit 1
  }

  ORDER_ID="$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["order_id"])' "$TMP/checkout.json")"
  echo "Checkout HTTP 201; order_id=$ORDER_ID"

  # Poll until payment reaches a terminal state.
  DEADLINE=$((SECONDS + 30))
  while true; do
    ORDER_JSON="$(curl -fsS "$API/orders/$ORDER_ID")"
    STATUS="$(printf '%s' "$ORDER_JSON" |
      python -c 'import json,sys; print(json.load(sys.stdin)["status"])')"

    [[ "$STATUS" == "CONFIRMED" || "$STATUS" == "PAYMENT_DECLINED" ]] && break

    if (( SECONDS >= DEADLINE )); then
      echo "Timed out waiting for order $ORDER_ID; latest response:"
      printf '%s\n' "$ORDER_JSON"
      exit 1
    fi
    sleep 0.2
  done

  echo "Order result: $STATUS"

  if [[ "$STATUS" == "PAYMENT_DECLINED" ]]; then
    printf '%s' "$ORDER_JSON" | python -c '
import json,sys
o = json.load(sys.stdin)
print("reservation_status={} fulfilment={}".format(
    o["reservation_status"], o["fulfilment"]))
assert o["status"] == "PAYMENT_DECLINED"
assert o["reservation_status"] == "RELEASED"
assert o["fulfilment"] == []
'

    AFTER="$(position)"
    echo "Before reservation (initial reserved sold available): $BEFORE"
    echo "After decline     (initial reserved sold available): $AFTER"

    [[ "$BEFORE" == "$AFTER" ]] || {
      echo "FAIL: inventory did not return to its prior level"
      exit 1
    }

    echo "PASS: PAYMENT_DECLINED; reservation released; no allocation; stock restored."
    exit 0
  fi

  echo "Payment confirmed on this attempt; trying another order for a decline."
done

echo "No declined payment in $MAX_ATTEMPTS attempts. Run the script again."
exit 1
```

The checkout request initially returns `201 Created`; the script polls
`GET /orders/{order_id}` until the order is `CONFIRMED` or `PAYMENT_DECLINED`.
For a declined payment, expected output includes
`reservation_status=RELEASED fulfilment=[]` and matching before/after
inventory counters.

To inspect an order by ID, use the ID printed by the script (or replace the
example ID below with an order ID from your API logs):
# to check the status of payment
```bash
ORDER_ID="5aaf2cf6-0966-4760-9ebe-2c9cdc777a03"  # you have to take order id from the log shown.

curl -fsS "http://localhost:8001/orders/$ORDER_ID" |
  python -c 'import json,sys; o=json.load(sys.stdin); print("status={} reservation_status={} fulfilment={}".format(o["status"], o["reservation_status"], o["fulfilment"]))'
```

For a declined payment, this prints
`status=PAYMENT_DECLINED reservation_status=RELEASED fulfilment=[]`.
If the order is still pending, run the command again after a short wait.

### Manually verify payment-unknown reconciliation

With both API replicas running in Terminal 1, run this block in Terminal 2.
Keep `docker compose logs` in Terminal 1. The mock provider produces a
temporary unknown outcome for some generated order IDs. The script retries
until it observes `PAYMENT_UNKNOWN`, checks that stock remains reserved and
unsold during that state, then verifies the provider reconciliation result.

```bash
set -euo pipefail

API="http://localhost:8001"
RUN_ID="$(date +%s)-$$-$RANDOM"
SKU="unknown-test-$RUN_ID"
NODE="unknown-node-$RUN_ID"
MAX_ATTEMPTS=100

# Seed enough units for retries.
curl -fsS -X POST "$API/inventory" \
  -H "Idempotency-Key: seed-$RUN_ID" \
  -H 'Content-Type: application/json' \
  -d "{\"nodes\":[{\"node_id\":\"$NODE\",\"distance_km\":1}],\"stock\":[{\"sku\":\"$SKU\",\"node_id\":\"$NODE\",\"quantity\":$MAX_ATTEMPTS}]}" >/dev/null

# Print: initial_qty reserved_qty sold_qty physical_available
position() {
  curl -fsS "$API/inventory" |
    python -c 'import json,sys; sku=sys.argv[1]; r=next(x for x in json.load(sys.stdin) if x["sku"] == sku); print("{} {} {} {}".format(r["initial_qty"], r["reserved_qty"], r["sold_qty"], r["physical_available"]))' \
      "$SKU"
}

for ((attempt = 1; attempt <= MAX_ATTEMPTS; attempt++)); do
  BEFORE="$(position)"

  HOLD="$(curl -fsS -X POST "$API/reservations" \
    -H "Idempotency-Key: hold-$RUN_ID-$attempt" \
    -H 'Content-Type: application/json' \
    -d "{\"lines\":[{\"sku\":\"$SKU\",\"quantity\":1}]}")"
  RESERVATION_ID="$(printf '%s' "$HOLD" |
    python -c 'import json,sys; print(json.load(sys.stdin)["reservation_id"])')"

  CHECKOUT="$(curl -fsS -X POST "$API/checkout" \
    -H "Idempotency-Key: checkout-$RUN_ID-$attempt" \
    -H 'Content-Type: application/json' \
    -d "{\"reservation_id\":\"$RESERVATION_ID\"}")"
  ORDER_ID="$(printf '%s' "$CHECKOUT" |
    python -c 'import json,sys; print(json.load(sys.stdin)["order_id"])')"

  echo "Attempt $attempt: order_id=$ORDER_ID"
  UNKNOWN_SEEN=0
  LAST_STATUS=""
  DEADLINE=$((SECONDS + 30))

  # Poll frequently so the temporary PAYMENT_UNKNOWN state is observed.
  while true; do
    ORDER="$(curl -fsS "$API/orders/$ORDER_ID")"
    STATUS="$(printf '%s' "$ORDER" |
      python -c 'import json,sys; print(json.load(sys.stdin)["status"])')"

    if [[ "$STATUS" != "$LAST_STATUS" ]]; then
      echo "Order status: $STATUS"
      LAST_STATUS="$STATUS"
    fi

    if [[ "$STATUS" == "PAYMENT_UNKNOWN" && "$UNKNOWN_SEEN" == "0" ]]; then
      UNKNOWN_SEEN=1
      DURING="$(position)"
      echo "Before unknown (initial reserved sold available): $BEFORE"
      echo "During unknown (initial reserved sold available): $DURING"

      # While outcome is unknown, the unit must remain reserved—not sold.
      python -c '
import sys
before = list(map(int, sys.argv[1].split()))
during = list(map(int, sys.argv[2].split()))
assert during[0] == before[0]
assert during[1] == before[1] + 1
assert during[2] == before[2]
assert during[3] == before[3] - 1
print("PASS: stock remains reserved and unsold during PAYMENT_UNKNOWN.")
' "$BEFORE" "$DURING"
    fi

    if [[ "$STATUS" == "CONFIRMED" || "$STATUS" == "PAYMENT_DECLINED" ]]; then
      break
    fi

    if (( SECONDS >= DEADLINE )); then
      echo "Timed out waiting for order $ORDER_ID:"
      printf '%s\n' "$ORDER"
      exit 1
    fi
    sleep 0.05
  done

  # Try another order if this one did not expose the temporary unknown state.
  if [[ "$UNKNOWN_SEEN" == "0" ]]; then
    echo "This order did not expose PAYMENT_UNKNOWN; trying another."
    continue
  fi

  printf '%s' "$ORDER" | python -c '
import json,sys
o = json.load(sys.stdin)
print("Final status={} reservation_status={} fulfilment={}".format(
    o["status"], o["reservation_status"], o["fulfilment"]))
if o["status"] == "CONFIRMED":
    assert o["reservation_status"] == "CONSUMED"
    assert len(o["fulfilment"]) == 1
elif o["status"] == "PAYMENT_DECLINED":
    assert o["reservation_status"] == "RELEASED"
    assert o["fulfilment"] == []
else:
    raise AssertionError("Unexpected terminal status: " + o["status"])
'

  AFTER="$(position)"
  echo "After reconciliation (initial reserved sold available): $AFTER"

  if [[ "$STATUS" == "CONFIRMED" ]]; then
    python -c '
import sys
before = list(map(int, sys.argv[1].split()))
after = list(map(int, sys.argv[2].split()))
assert after[0] == before[0]
assert after[1] == before[1]
assert after[2] == before[2] + 1
assert after[3] == before[3] - 1
print("PASS: provider charged; order confirmed and stock sold.")
' "$BEFORE" "$AFTER"
  else
    [[ "$BEFORE" == "$AFTER" ]] || {
      echo "FAIL: declined payment did not restore stock"
      exit 1
    }
    echo "PASS: provider did not charge; reservation released and stock restored."
  fi

  exit 0
done

echo "No PAYMENT_UNKNOWN state observed in $MAX_ATTEMPTS attempts; run again."
exit 1
```

### Manually verify fewest shipments

With both API replicas running, run this block in Bash. It seeds the W1, S7,
and W2 example, reserves one unit of each SKU, and asserts that all three are
assigned to W2 in one shipment. The unique IDs keep this test separate from
other inventory.

```bash
set -euo pipefail

API="http://localhost:8001"
RUN_ID="$(date +%s)-$$-$RANDOM"
W1="W1-$RUN_ID"
S7="S7-$RUN_ID"
W2="W2-$RUN_ID"
A="A-$RUN_ID"
B="B-$RUN_ID"
C="C-$RUN_ID"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# Seed: W1 has A/B, S7 has C, and W2 has A/B/C.
SEED_HTTP="$(curl -sS -o "$TMP/seed.json" -w '%{http_code}' \
  -X POST "$API/inventory" \
  -H "Idempotency-Key: seed-$RUN_ID" \
  -H 'Content-Type: application/json' \
  -d "{\"nodes\":[{\"node_id\":\"$W1\",\"distance_km\":10},{\"node_id\":\"$S7\",\"distance_km\":5},{\"node_id\":\"$W2\",\"distance_km\":40}],\"stock\":[{\"sku\":\"$A\",\"node_id\":\"$W1\",\"quantity\":1},{\"sku\":\"$B\",\"node_id\":\"$W1\",\"quantity\":1},{\"sku\":\"$C\",\"node_id\":\"$S7\",\"quantity\":1},{\"sku\":\"$A\",\"node_id\":\"$W2\",\"quantity\":1},{\"sku\":\"$B\",\"node_id\":\"$W2\",\"quantity\":1},{\"sku\":\"$C\",\"node_id\":\"$W2\",\"quantity\":1}]}")"

[[ "$SEED_HTTP" == "201" ]] || {
  echo "Inventory seed failed: HTTP $SEED_HTTP"
  cat "$TMP/seed.json"
  exit 1
}

HOLD_HTTP="$(curl -sS -o "$TMP/hold.json" -w '%{http_code}' \
  -X POST "$API/reservations" \
  -H "Idempotency-Key: reserve-$RUN_ID" \
  -H 'Content-Type: application/json' \
  -d "{\"lines\":[{\"sku\":\"$A\",\"quantity\":1},{\"sku\":\"$B\",\"quantity\":1},{\"sku\":\"$C\",\"quantity\":1}]}")"

[[ "$HOLD_HTTP" == "201" ]] || {
  echo "Reservation failed: HTTP $HOLD_HTTP"
  cat "$TMP/hold.json"
  exit 1
}

echo "Reservation: HTTP 201 Created"

python -c '
import json,sys
result = json.load(open(sys.argv[1]))
a,b,c,w1,s7,w2 = sys.argv[2:]
expected = {a:{w2:1}, b:{w2:1}, c:{w2:1}}
print("hold_placement={}".format(json.dumps(result["hold_placement"], sort_keys=True)))
print("shipments={}".format(result["shipments"]))
print("total_distance_km={}".format(result["total_distance_km"]))
assert result["hold_placement"] == expected, "Expected all items to ship from W2"
assert result["shipments"] == 1, "Expected exactly one shipment"
assert result["total_distance_km"] == 40
assert result["optimizer"]["optimal"] is True
print("PASS: one shipment from W2; nearest-per-line would use W1 and S7.")
' "$TMP/hold.json" "$A" "$B" "$C" "$W1" "$S7" "$W2"
```

### Manually verify safety stock

With both API replicas running, run this Bash block. It seeds S7 with 3 units
and 2 units of safety stock, then requests 2 units. Since the warehouse can
fulfill the full request in one shipment, the allocator should leave S7's one
online-saleable unit untouched and allocate both units from the warehouse.

```bash
set -euo pipefail

API="http://localhost:8001"
RUN_ID="$(date +%s)-$$-$RANDOM"
SKU="A-$RUN_ID"
S7="S7-$RUN_ID"
WAREHOUSE="WH-$RUN_ID"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

SEED_HTTP="$(curl -sS -o "$TMP/seed.json" -w '%{http_code}' \
  -X POST "$API/inventory" \
  -H "Idempotency-Key: seed-$RUN_ID" \
  -H 'Content-Type: application/json' \
  -d "{\"nodes\":[{\"node_id\":\"$S7\",\"distance_km\":5},{\"node_id\":\"$WAREHOUSE\",\"distance_km\":10}],\"stock\":[{\"sku\":\"$SKU\",\"node_id\":\"$S7\",\"quantity\":3,\"safety_stock\":2},{\"sku\":\"$SKU\",\"node_id\":\"$WAREHOUSE\",\"quantity\":2,\"safety_stock\":0}]}")"

[[ "$SEED_HTTP" == "201" ]] || {
  echo "Inventory seed failed: HTTP $SEED_HTTP"
  cat "$TMP/seed.json"
  exit 1
}

# Verify S7 has only one unit available for online sale.
curl -fsS "$API/inventory" |
  python -c '
import json,sys
sku,s7 = sys.argv[1:]
row = next(r for r in json.load(sys.stdin) if r["sku"] == sku and r["node_id"] == s7)
print("S7 online_available={}".format(row["online_available"]))
assert row["online_available"] == 1
' "$SKU" "$S7"

HOLD_HTTP="$(curl -sS -o "$TMP/hold.json" -w '%{http_code}' \
  -X POST "$API/reservations" \
  -H "Idempotency-Key: hold-$RUN_ID" \
  -H 'Content-Type: application/json' \
  -d "{\"lines\":[{\"sku\":\"$SKU\",\"quantity\":2}]}")"

[[ "$HOLD_HTTP" == "201" ]] || {
  echo "Reservation failed: HTTP $HOLD_HTTP"
  cat "$TMP/hold.json"
  exit 1
}

echo "Reservation: HTTP 201 Created"

python -c '
import json,sys
result = json.load(open(sys.argv[1]))
sku,s7,warehouse = sys.argv[2:]
allocation = result["hold_placement"][sku]
print("allocation={}".format(json.dumps(allocation, sort_keys=True)))
print("shipments={}".format(result["shipments"]))
assert allocation == {warehouse: 2}, "Expected both units from the warehouse"
assert allocation.get(s7, 0) <= 1, "Safety stock was exceeded at S7"
assert result["shipments"] == 1
print("PASS: S7 safety stock is preserved; the two units come from the warehouse.")
' "$TMP/hold.json" "$SKU" "$S7" "$WAREHOUSE"
```

The expected result is `S7 online_available=1`, an allocation of 2 units from
the warehouse, and `shipments=1`. The reservation is held; checkout is not
started by this test.

### Manually verify concurrent checkout idempotency

With PostgreSQL and both API replicas running, run this Bash block from the
repository root. It creates a reservation, then sends checkout requests to
both replicas concurrently with the same idempotency key. It checks that both
requests return the same `201` response and that only one order exists for the
reservation.

```bash
set -euo pipefail

API1="http://localhost:8001"
API2="http://localhost:8002"
RUN_ID="$(date +%s)-$$-$RANDOM"
SKU="replay-$RUN_ID"
NODE="replay-node-$RUN_ID"
KEY="k-77-$RUN_ID"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# Seed one unit and reserve it.
curl -fsS -X POST "$API1/inventory" \
  -H "Idempotency-Key: seed-$RUN_ID" \
  -H 'Content-Type: application/json' \
  -d "{\"nodes\":[{\"node_id\":\"$NODE\",\"distance_km\":1}],\"stock\":[{\"sku\":\"$SKU\",\"node_id\":\"$NODE\",\"quantity\":1}]}" >/dev/null

HOLD="$(curl -fsS -X POST "$API1/reservations" \
  -H "Idempotency-Key: hold-$RUN_ID" \
  -H 'Content-Type: application/json' \
  -d "{\"lines\":[{\"sku\":\"$SKU\",\"quantity\":1}]}")"
RESERVATION_ID="$(printf '%s' "$HOLD" |
  python -c 'import json,sys; print(json.load(sys.stdin)["reservation_id"])')"

# Retry the same checkout concurrently through both replicas with the same key.
curl -sS -o "$TMP/r1.json" -w '%{http_code}' \
  -X POST "$API1/checkout" \
  -H "Idempotency-Key: $KEY" \
  -H 'Content-Type: application/json' \
  -d "{\"reservation_id\":\"$RESERVATION_ID\"}" > "$TMP/r1.status" &
PID1=$!

curl -sS -o "$TMP/r2.json" -w '%{http_code}' \
  -X POST "$API2/checkout" \
  -H "Idempotency-Key: $KEY" \
  -H 'Content-Type: application/json' \
  -d "{\"reservation_id\":\"$RESERVATION_ID\"}" > "$TMP/r2.status" &
PID2=$!

wait "$PID1"
wait "$PID2"

STATUS1="$(cat "$TMP/r1.status")"
STATUS2="$(cat "$TMP/r2.status")"
echo "Replica 1: HTTP $STATUS1 $(cat "$TMP/r1.json")"
echo "Replica 2: HTTP $STATUS2 $(cat "$TMP/r2.json")"

[[ "$STATUS1" == "201" && "$STATUS2" == "201" ]] || {
  echo "FAIL: expected HTTP 201 from both requests"
  exit 1
}

python -c '
import json,sys
a = json.load(open(sys.argv[1]))
b = json.load(open(sys.argv[2]))
assert a == b, "Checkout responses differ"
print("order_id={}".format(a["order_id"]))
print("order_status={}".format(a["status"]))
' "$TMP/r1.json" "$TMP/r2.json"

ORDER_COUNT="$(docker compose exec -T db psql -U aptos -d inventory -Atc \
  "SELECT count(*) FROM orders WHERE reservation_id = '$RESERVATION_ID';" |
  tr -d '\r')"

echo "Orders for reservation: $ORDER_COUNT"
[[ "$ORDER_COUNT" == "1" ]] || {
  echo "FAIL: expected exactly one order"
  exit 1
}

echo "PASS: same checkout result from both replicas; exactly one order created."
```

Both responses should have HTTP `201` and the same order ID. The order may
initially be `CHECKOUT_PENDING`; payment processing continues asynchronously.

The payment outcome is deterministic for each generated order ID, but the
checkout test does not force a particular decline or timeout; it checks that the
observed outcome reaches a valid terminal state and preserves stock. The
standalone `python -m pytest -q tests/test_payment_simulation.py` checks the
mock provider's deterministic outcome distribution.

The load-and-restart check is a resilience smoke test, not a deterministic
crash-at-the-exact-instruction-after-payment test. Seed the 50-SKU test
inventory first. The harness kills and restarts the selected local Compose
replica after the configured number of completed requests, retries transport
failures through the other replica, and performs the 500 idempotency replays:

```bash
python harness/load.py \
  --url http://localhost:8001 --url2 http://localhost:8002 \
  --requests 5000 --workers 32 --skus 50 --replay-count 500 \
  --kill-replica api1 --kill-after 2500
```

After it finishes, run `python harness/invariants.py --url
http://localhost:8002`.

### Inspect an order after recovery

Use the order ID printed by the crash/recovery test or found in the API logs.
The example below uses an ID from a sample run; replace it with your order ID.
The API response shows the final order and fulfilment, while the database query
shows the persisted payment outcome and timeout flag.

```bash
ORDER_ID="a5716ddb-9f45-4d00-8578-008fc16f5dc7"

curl -fsS "http://localhost:8002/orders/$ORDER_ID" |
  python -m json.tool

docker compose exec -T db psql -U aptos -d inventory -P pager=off -c "
SELECT o.id, o.status AS order_status, r.status AS reservation_status,
       p.outcome, p.timed_out
FROM orders o
JOIN reservations r ON r.id = o.reservation_id
LEFT JOIN mock_payments p ON p.order_id = o.id
WHERE o.id = '$ORDER_ID';
"
```

An order may be `PAYMENT_UNKNOWN` temporarily. Re-run the API request to
observe reconciliation; a charged result should eventually be `CONFIRMED` with
fulfilment, while a declined result should be `PAYMENT_DECLINED` with a
released reservation and no fulfilment.

### Crash mid-saga

Run this from the repository root against a disposable test database with both
replicas healthy and no other unfinished checkouts. It stops `api2` so `api1`
is the only worker, then retries until it finds a persisted charged payment
whose order is still waiting for reconciliation. The script kills and restarts
`api1`, verifies that the order is allocated, and starts `api2` again on exit.
The unique test SKU is left in the database.

```bash
#!/usr/bin/env bash
set -euo pipefail

API1="http://localhost:8001"
API2="http://localhost:8002"
MAX_ATTEMPTS=500

RUN_ID="$(date +%s)-$$-$RANDOM"
SKU="crash-$RUN_ID"
NODE="crash-node-$RUN_ID"

curl -fsS "$API1/health" >/dev/null
curl -fsS "$API2/health" >/dev/null

# Isolate api1 as the only worker. Restore api2 even if this script exits early.
docker compose stop api2
trap 'docker compose start api2' EXIT

# Seed enough units for retries.
curl -fsS -X POST "$API1/inventory" \
  -H "Idempotency-Key: seed-$RUN_ID" \
  -H 'Content-Type: application/json' \
  -d "{\"nodes\":[{\"node_id\":\"$NODE\",\"distance_km\":1}],\"stock\":[{\"sku\":\"$SKU\",\"node_id\":\"$NODE\",\"quantity\":$MAX_ATTEMPTS}]}" \
  >/dev/null

TARGET_ORDER_ID=""

for ((attempt = 1; attempt <= MAX_ATTEMPTS; attempt++)); do
  HOLD="$(curl -fsS -X POST "$API1/reservations" \
    -H "Idempotency-Key: hold-$RUN_ID-$attempt" \
    -H 'Content-Type: application/json' \
    -d "{\"lines\":[{\"sku\":\"$SKU\",\"quantity\":1}]}")"

  RESERVATION_ID="$(printf '%s' "$HOLD" |
    python -c 'import json,sys; print(json.load(sys.stdin)["reservation_id"])')"

  CHECKOUT="$(curl -fsS -X POST "$API1/checkout" \
    -H "Idempotency-Key: checkout-$RUN_ID-$attempt" \
    -H 'Content-Type: application/json' \
    -d "{\"reservation_id\":\"$RESERVATION_ID\"}")"

  ORDER_ID="$(printf '%s' "$CHECKOUT" |
    python -c 'import json,sys; print(json.load(sys.stdin)["order_id"])')"

  echo "Attempt $attempt: order_id=$ORDER_ID"
  ORDER_DEADLINE=$((SECONDS + 30))
  ORDER_FINISHED=0

  while (( SECONDS < ORDER_DEADLINE )); do
    ORDER="$(curl -fsS "$API1/orders/$ORDER_ID")"
    STATUS="$(printf '%s' "$ORDER" |
      python -c 'import json,sys; print(json.load(sys.stdin)["status"])')"

    if [[ "$STATUS" == "PAYMENT_UNKNOWN" ]]; then
      PAYMENT="$(docker compose exec -T db psql -U aptos -d inventory -Atqc \
        "SELECT outcome || '|' || CASE WHEN timed_out THEN '1' ELSE '0' END
         FROM mock_payments WHERE order_id = '$ORDER_ID';" |
        tr -d '\r')"

      if [[ "$PAYMENT" == "CHARGED|1" ]]; then
        # Confirm payment is persisted while stock is still reserved and unsold.
        printf '%s' "$ORDER" | python -c '
import json,sys
order = json.load(sys.stdin)
assert order["status"] == "PAYMENT_UNKNOWN", order
assert order["reservation_status"] == "CHECKOUT_PENDING", order
assert order["fulfilment"] == [], order
print("Payment is CHARGED; reservation is still held; fulfilment is empty.")
'

        TARGET_ORDER_ID="$ORDER_ID"
        echo "Killing api1 while the charged order is awaiting reconciliation..."
        docker compose kill -s KILL api1
        docker compose up -d api1
        break 2
      fi
    elif [[ "$STATUS" == "CONFIRMED" || "$STATUS" == "PAYMENT_DECLINED" ]]; then
      ORDER_FINISHED=1
      break
    fi

    sleep 0.02
  done

  if [[ "$ORDER_FINISHED" != "1" ]]; then
    echo "Timed out waiting for order $ORDER_ID to finish." >&2
    exit 1
  fi
done

if [[ -z "$TARGET_ORDER_ID" ]]; then
  echo "No charged timeout found in $MAX_ATTEMPTS attempts; run again." >&2
  exit 1
fi

# Wait for the restarted api1 to become healthy.
API_READY=0
for ((second = 1; second <= 60; second++)); do
  if curl -fsS "$API1/health" >/dev/null 2>&1; then
    API_READY=1
    break
  fi
  sleep 1
done

if [[ "$API_READY" != "1" ]]; then
  echo "api1 did not become healthy after restart." >&2
  exit 1
fi

# Wait for the restarted worker to reconcile and allocate.
RECOVERY_DEADLINE=$((SECONDS + 60))
RECOVERED=0
while (( SECONDS < RECOVERY_DEADLINE )); do
  FINAL_ORDER="$(curl -fsS "$API1/orders/$TARGET_ORDER_ID")"
  FINAL_STATUS="$(printf '%s' "$FINAL_ORDER" |
    python -c 'import json,sys; print(json.load(sys.stdin)["status"])')"

  if [[ "$FINAL_STATUS" == "CONFIRMED" || "$FINAL_STATUS" == "PAYMENT_DECLINED" ]]; then
    RECOVERED=1
    break
  fi
  sleep 0.1
done

if [[ "$RECOVERED" != "1" ]]; then
  echo "Order $TARGET_ORDER_ID did not reach a terminal state after restart." >&2
  exit 1
fi

printf '%s' "$FINAL_ORDER" | python -c '
import json,sys
order = json.load(sys.stdin)
print("Recovered order:", order)
assert order["status"] == "CONFIRMED", order
assert order["reservation_status"] == "CONSUMED", order
assert len(order["fulfilment"]) == 1, order
print("PASS: restarted api1 reconciled the charged payment and allocated the order.")
'

# Verify no reservation remains for the test SKU and stock was not oversold.
POSITION="$(docker compose exec -T db psql -U aptos -d inventory -Atqc \
  "SELECT initial_qty || '|' || sold_qty || '|' || reserved_qty || '|' ||
          (initial_qty - sold_qty - reserved_qty)
   FROM inventory WHERE sku = '$SKU' AND node_id = '$NODE';" |
  tr -d '\r')"

python -c '
import sys
initial, sold, reserved, available = map(int, sys.argv[1].split("|"))
assert reserved == 0, f"reserved_qty={reserved}"
assert initial == sold + reserved + available, (initial, sold, reserved, available)
assert sold >= 1, f"sold_qty={sold}"
print(f"PASS: initial={initial} sold={sold} reserved={reserved} available={available}")
' "$POSITION"
```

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

To exercise replica recovery, run the load test in Terminal 2 and, while it is
active, run this command in Terminal 2 as well (in another shell tab or after
the load test is configured to run in the background). Keep Docker output in
Terminal 1:

```bash
docker compose kill -s KILL api1
docker compose up -d api1
```

After the load test completes, run `python harness/invariants.py --url http://localhost:8002`. The load harness waits up to 6 minutes for reservations to finish processing. `docker compose down -v` removes the named database volume so the sample dataset can be reseeded. The harness scripts are separate from application code: `invariants.py` checks stock conservation, shard totals, active reservation mappings, safety floors, and confirmed fulfilment; `load.py` creates concurrent holds/checkouts across both replicas, replays 500 checkout keys, and can kill/restart a replica.

There is no customer-initiated reservation-cancellation endpoint in the current API. Reservations are released automatically after expiry or a confirmed payment decline; the expiry test covers the former and the checkout test covers the latter when that simulated outcome occurs.

### Definition-of-done validation

Run these checks with PostgreSQL and both API replicas running. Seed a clean,
disposable inventory before the load test; `--stock-units 1200` distributes
1,200 units total across the generated SKU/node positions.
This runner checks the allocation baseline and general replica recovery. Also
run the earlier **Manually verify payment-unknown reconciliation** and
**Crash mid-saga** Bash blocks: they specifically test the unknown-payment
state and recovery after a persisted charged payment.

```bash
set -euo pipefail

RUN_ID="$(date +%s)-$$"
SKU_PREFIX="DOD-$RUN_ID-"
NODE_PREFIX="DOD-$RUN_ID-"

echo "[1/7] Checking both API replicas..."
curl -fsS http://localhost:8001/health
curl -fsS http://localhost:8002/health

# Seed 50 SKUs, five warehouses, 200 stores, and 1,200 total units.
echo "[2/7] Seeding isolated test inventory..."
python -u harness/generate.py --url http://localhost:8001 \
  --skus 50 --warehouses 5 --stores 200 --stock-units 1200 --seed 73 \
  --sku-prefix "$SKU_PREFIX" --node-prefix "$NODE_PREFIX"

# Send 5,000 attempts, replay 500 checkout keys, kill/restart api1 mid-run,
# and wait up to 6 minutes for reservations to clear. The load script prints
# progress every 250 completed attempts for this request count.
echo "[3/7] Running the 5,000-attempt SIGKILL/replay recovery test..."
python -u harness/load.py \
  --url http://localhost:8001 --url2 http://localhost:8002 \
  --requests 5000 --workers 32 --skus 50 --sku-prefix "$SKU_PREFIX" \
  --replay-count 500 --kill-replica api1 --kill-after 2500 \
  --wait-seconds 360

# Check stock conservation, non-negative counters, and safety stock using
# the API container's database connection.
echo "[4/7] Checking inventory and fulfilment invariants..."
docker compose exec -T api2 python - --url http://localhost:8000 \
  < harness/invariants.py

# Compare optimized split-shipment rate with the greedy baseline.
echo "[5/7] Comparing allocation with the greedy baseline..."
python -u -m harness.allocation_benchmark

# Measure local single-row versus sharded-counter throughput.
echo "[6/7] Measuring hot-SKU counter throughput..."
python harness/hot_sku_benchmark.py --requests 10000 --workers 32

# Verify concurrent checkout idempotency and replica-race behavior.
echo "[7/7] Running checkout and replica-race integration tests..."
DATABASE_URL="postgresql://aptos:aptos@localhost:5432/inventory" \
  python -m pytest -q tests/test_postgres_concurrency.py tests/test_checkout_api.py
```

The allocation audit below should return zero rows; it checks that confirmed
fulfilment totals match the aggregate sharded sold quantity:

```bash
docker compose exec -T db psql -U aptos -d inventory -P pager=off -c "
SELECT p.sku, p.node_id, p.sold_qty,
       COALESCE(f.allocated_qty, 0) AS allocated_qty
FROM inventory_positions AS p
LEFT JOIN (
    SELECT f.sku, f.node_id, SUM(f.quantity) AS allocated_qty
    FROM order_fulfilment AS f
    JOIN orders AS o ON o.id = f.order_id
    WHERE o.status = 'CONFIRMED'
    GROUP BY f.sku, f.node_id
) AS f ON f.sku = p.sku AND f.node_id = p.node_id
WHERE COALESCE(f.allocated_qty, 0) <> p.sold_qty;
"
```

To inject a replica failure manually instead of using `--kill-replica`, start
the load command in Terminal 2, then run the following command from another
shell in Terminal 2 while it is active. Keep Docker output in Terminal 1:

```bash
docker compose kill -s KILL api1
docker compose up -d api1
```

Then rerun `python harness/invariants.py --url http://localhost:8002`. This is
a resilience smoke test; the automated `--kill-replica` option performs the
same kill/restart, retries interrupted HTTP requests with the original
idempotency key, and verifies that the surviving service eventually clears
reservations. The automated allocation benchmark fails if the optimized split
rate is equal to or above the greedy baseline. The hot-SKU benchmark reports
the measured local throughput gain; results depend on host and database load.

### Test Level 3 hot-SKU sharding and allocation explanation

Run this from the repository root with both API replicas and PostgreSQL
available. It measures the single-row versus 16-shard write rates, verifies
that the sharded path is faster in this run, confirms the API created 16
shards for the seeded SKU, then checks the allocation explanation response.

```bash
set -euo pipefail

API1="http://localhost:8001"
API2="http://localhost:8002"
RUN_ID="$(date +%s)-$$-$RANDOM"
SKU="level3-$RUN_ID"
NODE="level3-node-$RUN_ID"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT

# Benchmark persisted single-row and sharded counter writes in PostgreSQL.
docker compose exec -T api1 python - --requests 10000 --workers 32 \
  < harness/hot_sku_benchmark.py | tee "$TMP/hot-sku.txt"
GAIN="$(awk -F= '/^throughput_gain_percent=/{print $2}' "$TMP/hot-sku.txt")"
[[ -n "$GAIN" ]] || {
  echo "FAIL: benchmark did not report throughput_gain_percent"
  exit 1
}
awk -v gain="$GAIN" 'BEGIN { exit !(gain > 0) }' || {
  echo "FAIL: this benchmark run showed no positive sharding throughput gain ($GAIN%)"
  exit 1
}
echo "PASS: measured sharded-counter throughput gain was ${GAIN}%"

# Seed a node and hold stock through the real reservation API.
SEED_STATUS="$(curl -sS -o "$TMP/seed.json" -w '%{http_code}' \
  -X POST "$API1/inventory" \
  -H "Idempotency-Key: level3-seed-$RUN_ID" \
  -H 'Content-Type: application/json' \
  -d "{\"nodes\":[{\"node_id\":\"$NODE\",\"distance_km\":12.5}],\"stock\":[{\"sku\":\"$SKU\",\"node_id\":\"$NODE\",\"quantity\":8,\"safety_stock\":2}]}")"
[[ "$SEED_STATUS" == "201" ]] || {
  echo "FAIL: inventory seed returned HTTP $SEED_STATUS"
  cat "$TMP/seed.json"
  exit 1
}

HOLD_STATUS="$(curl -sS -o "$TMP/hold.json" -w '%{http_code}' \
  -X POST "$API1/reservations" \
  -H "Idempotency-Key: level3-hold-$RUN_ID" \
  -H 'Content-Type: application/json' \
  -d "{\"lines\":[{\"sku\":\"$SKU\",\"quantity\":3}]}")"
[[ "$HOLD_STATUS" == "201" ]] || {
  echo "FAIL: reservation returned HTTP $HOLD_STATUS"
  cat "$TMP/hold.json"
  exit 1
}
RESERVATION_ID="$(python -c 'import json,sys; print(json.load(open(sys.argv[1]))["reservation_id"])' "$TMP/hold.json")"

# Confirm the actual API reservation occupied shard counters, not just the benchmark tables.
SHARD_TOTAL="$(docker compose exec -T db psql -U aptos -d inventory -Atc \
  "SELECT COUNT(*)::text || ':' || COALESCE(SUM(reserved_qty),0)::text FROM inventory_shards WHERE sku='$SKU' AND node_id='$NODE';" |
  tr -d '\r')"
[[ "$SHARD_TOTAL" == "16:3" ]] || {
  echo "FAIL: expected 16 shards holding 3 units; got $SHARD_TOTAL"
  exit 1
}
echo "PASS: API reservation is held across 16 stock shards (3 units total)"

# Fetch the saved explanation from the other replica and validate its rationale and distances.
curl -fsS "$API2/reservations/$RESERVATION_ID/explanation" \
  -o "$TMP/explanation.json"
python - "$TMP/explanation.json" "$RESERVATION_ID" "$SKU" "$NODE" <<'PY'
import json
import math
import sys

with open(sys.argv[1], encoding="utf-8") as file:
    result = json.load(file)
reservation_id, sku, expected_node = sys.argv[2:]
explanation = result["explanation"]
assert result["reservation_id"] == reservation_id
assert result["reservation_status"] == "HELD"
assert explanation["objective"]["primary"] == "minimize shipment count"
assert explanation["objective"]["secondary"] == "minimize total distance across selected nodes"
assert explanation["shipments"] == 1
assert math.isclose(explanation["total_distance_km"], 12.5)
assert len(explanation["selected_nodes"]) == 1
node = explanation["selected_nodes"][0]
assert node["node_id"] == expected_node
assert math.isclose(node["distance_km"], 12.5)
assert node["reason"]
assert node["lines"] == [{
    "sku": sku,
    "quantity": 3,
    "online_capacity_at_reservation": 6,
}]
print(f"PASS: {sku} allocated to {node['node_id']} at {node['distance_km']} km")
print(f"Why this node: {node['reason']}")
PY
```

The throughput comparison is a local microbenchmark, so results vary with
database and host load. If it reports no positive gain, rerun it on a quieter
machine; the API/shard and explanation assertions are independent checks.
