"""Small bounded PostgreSQL connection pool for API reads."""
from __future__ import annotations

from contextlib import contextmanager
import os
from threading import Condition
from time import monotonic
from typing import Iterator

import psycopg


class DatabaseUnavailable(RuntimeError):
    """The serving database cannot answer within configured limits."""


class ReadPool:
    def __init__(self, dsn: str, *, maximum: int = 4,
                 connect_timeout: int = 3, statement_timeout_ms: int = 2000,
                 acquire_timeout: float = 3.0):
        if not 1 <= maximum <= 8:
            raise ValueError("pool maximum must be between 1 and 8")
        if not 1 <= connect_timeout <= 30 or not 1 <= statement_timeout_ms <= 120_000:
            raise ValueError("database timeouts are out of bounds")
        if not 0.1 <= acquire_timeout <= 60:
            raise ValueError("pool acquisition timeout is out of bounds")
        self.dsn, self.maximum = dsn, maximum
        self.connect_timeout, self.statement_timeout_ms = connect_timeout, statement_timeout_ms
        self.acquire_timeout = acquire_timeout
        self._idle = []
        self._condition = Condition()
        self._created = 0
        self._closed = False

    @classmethod
    def from_environment(cls) -> "ReadPool":
        dsn = os.environ.get("SUS360_DATABASE_URL", "")
        return cls(dsn,
                   maximum=int(os.getenv("SUS360_API_POOL_MAX", "4")),
                   connect_timeout=int(os.getenv("SUS360_API_CONNECT_TIMEOUT", "3")),
                   statement_timeout_ms=int(os.getenv("SUS360_API_STATEMENT_TIMEOUT_MS", "2000")),
                   acquire_timeout=float(os.getenv("SUS360_API_POOL_ACQUIRE_TIMEOUT", "3")))

    def _new(self):
        if not self.dsn:
            raise DatabaseUnavailable("database is not configured")
        try:
            return psycopg.connect(self.dsn, connect_timeout=self.connect_timeout,
                                   options=(f"-c role=sus360_api_reader -c statement_timeout={self.statement_timeout_ms} "
                                            "-c default_transaction_read_only=on"))
        except psycopg.Error as exc:
            raise DatabaseUnavailable from exc

    @contextmanager
    def connection(self) -> Iterator:
        deadline = monotonic() + self.acquire_timeout
        conn = None
        while conn is None:
            create_connection = False
            with self._condition:
                while True:
                    if self._closed:
                        raise DatabaseUnavailable("pool closed")
                    while self._idle:
                        candidate = self._idle.pop()
                        if not candidate.closed:
                            conn = candidate
                            break
                        self._created -= 1
                        self._condition.notify_all()
                    if conn is not None:
                        break
                    if self._created < self.maximum:
                        self._created += 1  # Reserve a slot before connecting.
                        create_connection = True
                        break
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise DatabaseUnavailable("pool acquisition timed out")
                    self._condition.wait(remaining)
            if create_connection:
                try:
                    conn = self._new()
                except DatabaseUnavailable:
                    with self._condition:
                        self._created -= 1
                        self._condition.notify_all()
                    raise
                with self._condition:
                    if self._closed:
                        conn.close()
                        self._created -= 1
                        self._condition.notify_all()
                        raise DatabaseUnavailable("pool closed")
        try:
            yield conn
        except psycopg.Error as exc:
            raise DatabaseUnavailable from exc
        finally:
            if conn is not None:
                try:
                    conn.rollback()
                except psycopg.Error:
                    conn.close()
                with self._condition:
                    if conn.closed or self._closed:
                        conn.close()
                        self._created -= 1
                    else:
                        self._idle.append(conn)
                    self._condition.notify_all()

    def close(self):
        with self._condition:
            self._closed = True
            while self._idle:
                conn = self._idle.pop()
                conn.close()
                self._created -= 1
            self._condition.notify_all()
