"""Measure single-row versus sharded counter throughput on local PostgreSQL."""

import argparse
import concurrent.futures
import os
import time
import uuid

import psycopg
from psycopg import sql

SHARD_COUNT = 16


def dsn() -> str:
    return os.environ.get(
        "DATABASE_URL",
        "postgresql://aptos:aptos@localhost:5432/inventory",
    )


def _measure(query: str, requests: int, workers: int, sharded: bool) -> float:
    def update(worker_index: int) -> int:
        completed = 0
        with psycopg.connect(dsn()) as conn:
            for index in range(worker_index, requests, workers):
                if sharded:
                    conn.execute(query, (index % SHARD_COUNT,))
                else:
                    conn.execute(query)
                conn.commit()
                completed += 1
        return completed

    started = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
        completed = sum(executor.map(update, range(workers)))
    elapsed = time.perf_counter() - started
    if completed != requests:
        raise RuntimeError(f"Expected {requests} counter writes, completed {completed}")
    return elapsed


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--requests", type=int, default=10000)
    parser.add_argument("--workers", type=int, default=32)
    args = parser.parse_args()
    if args.requests <= 0 or args.workers <= 0:
        parser.error("--requests and --workers must be positive")

    schema_name = f"hot_sku_bench_{uuid.uuid4().hex}"
    with psycopg.connect(dsn()) as conn:
        schema = sql.Identifier(schema_name)
        baseline = sql.Identifier(schema_name, "single_counter")
        shards = sql.Identifier(schema_name, "sharded_counter")
        conn.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
        conn.execute(
            sql.SQL(
                "CREATE TABLE {} "
                "(id INTEGER PRIMARY KEY, capacity INTEGER NOT NULL, "
                "reserved INTEGER NOT NULL DEFAULT 0)"
            ).format(baseline)
        )
        conn.execute(
            sql.SQL(
                "CREATE TABLE {} "
                "(shard_id INTEGER PRIMARY KEY, capacity INTEGER NOT NULL, "
                "reserved INTEGER NOT NULL DEFAULT 0)"
            ).format(shards)
        )
        conn.execute(
            sql.SQL("INSERT INTO {} (id, capacity) VALUES (1, %s)").format(
                baseline
            ),
            (args.requests,),
        )
        shard_base, remainder = divmod(args.requests, SHARD_COUNT)
        with conn.cursor() as cursor:
            cursor.executemany(
                sql.SQL(
                    "INSERT INTO {} (shard_id, capacity) VALUES (%s, %s)"
                ).format(shards),
                [
                    (shard_id, shard_base + (shard_id < remainder))
                    for shard_id in range(SHARD_COUNT)
                ],
            )
        baseline_query = sql.SQL(
            "UPDATE {} SET reserved = reserved + 1 "
            "WHERE id = 1 AND reserved < capacity RETURNING id"
        ).format(baseline).as_string(conn)
        shard_query = sql.SQL(
            "UPDATE {} SET reserved = reserved + 1 "
            "WHERE shard_id = %s AND reserved < capacity RETURNING shard_id"
        ).format(shards).as_string(conn)

    try:
        baseline_seconds = _measure(
            baseline_query, args.requests, args.workers, sharded=False
        )
        sharded_seconds = _measure(
            shard_query, args.requests, args.workers, sharded=True
        )
        with psycopg.connect(dsn()) as conn:
            baseline_total = conn.execute(
                sql.SQL("SELECT SUM(reserved) FROM {}").format(baseline)
            ).fetchone()[0]
            sharded_total = conn.execute(
                sql.SQL("SELECT SUM(reserved) FROM {}").format(shards)
            ).fetchone()[0]
        if baseline_total != args.requests or sharded_total != args.requests:
            raise RuntimeError(
                "Counter benchmark did not persist every requested write: "
                f"baseline={baseline_total}, sharded={sharded_total}"
            )
    finally:
        with psycopg.connect(dsn()) as conn:
            conn.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(schema))

    baseline_rate = args.requests / baseline_seconds
    sharded_rate = args.requests / sharded_seconds
    gain_percent = (sharded_rate / baseline_rate - 1) * 100
    print(f"requests={args.requests} workers={args.workers} shards={SHARD_COUNT}")
    print(f"single_row_ops_per_second={baseline_rate:.1f}")
    print(f"sharded_ops_per_second={sharded_rate:.1f}")
    print(f"throughput_gain_percent={gain_percent:.1f}")


if __name__ == "__main__":
    main()
