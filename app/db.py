from __future__ import annotations

import os
from contextlib import contextmanager
from typing import Iterator

import psycopg
from psycopg.rows import dict_row


def dsn() -> str:
    return os.environ.get(
        "DATABASE_URL",
        "postgresql://aptos:aptos@localhost:5432/inventory",
    )


@contextmanager
def connection() -> Iterator[psycopg.Connection]:
    with psycopg.connect(dsn(), row_factory=dict_row) as conn:
        yield conn
