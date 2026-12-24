"""Optional rate cache shared by every worker process on one machine.

Each process keeps its own in-memory cache. This SQLite layer sits behind it, so
a rate fetched by one worker does not have to be fetched again by the others or
after a restart. The cache is an optimisation: any failure here is logged and
treated as a miss, never as a failed conversion.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from contextlib import closing
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation

logger = logging.getLogger("fx_api")

MAX_SHARED_ENTRIES = 100_000
_BUSY_TIMEOUT_SECONDS = 1.0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS rates (
    upstream TEXT NOT NULL,
    source TEXT NOT NULL,
    target TEXT NOT NULL,
    asked_date TEXT NOT NULL,
    rate TEXT NOT NULL,
    rate_date TEXT NOT NULL,
    expires_at REAL,
    PRIMARY KEY (upstream, source, target, asked_date)
)
"""


@dataclass(frozen=True)
class RateRecord:
    rate: Decimal
    rate_date: date


class SharedRateCache:
    """Blocking SQLite cache; call it from a worker thread."""

    def __init__(self, path: str, max_entries: int = MAX_SHARED_ENTRIES) -> None:
        self._path = path
        self._max_entries = max_entries
        with closing(self._connect()) as connection, connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        return sqlite3.connect(self._path, timeout=_BUSY_TIMEOUT_SECONDS)

    def get(
        self, upstream: str, source: str, target: str, asked_date: date
    ) -> tuple[RateRecord, float | None] | None:
        """Return the record and its remaining lifetime (None = never expires)."""

        try:
            with closing(self._connect()) as connection:
                row = connection.execute(
                    "SELECT rate, rate_date, expires_at FROM rates "
                    "WHERE upstream = ? AND source = ? AND target = ? "
                    "AND asked_date = ?",
                    (upstream, source, target, asked_date.isoformat()),
                ).fetchone()
            if row is None:
                return None
            # Rates are stored as text so that Decimal precision survives.
            record = RateRecord(Decimal(row[0]), date.fromisoformat(row[1]))
        except (sqlite3.Error, InvalidOperation, TypeError, ValueError) as error:
            logger.warning(
                "shared_cache_read_failed", extra={"reason": type(error).__name__}
            )
            return None

        if row[2] is None:
            return record, None
        # Wall-clock time, because monotonic clocks restart with the machine.
        remaining = row[2] - time.time()
        return (record, remaining) if remaining > 0 else None

    def put(
        self,
        upstream: str,
        source: str,
        target: str,
        asked_date: date,
        record: RateRecord,
        ttl_seconds: float | None,
    ) -> None:
        expires_at = None if ttl_seconds is None else time.time() + ttl_seconds
        try:
            with closing(self._connect()) as connection, connection:
                connection.execute(
                    "INSERT OR REPLACE INTO rates VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        upstream,
                        source,
                        target,
                        asked_date.isoformat(),
                        str(record.rate),
                        record.rate_date.isoformat(),
                        expires_at,
                    ),
                )
                # Row ids grow with every write, so this drops the oldest rows.
                connection.execute(
                    "DELETE FROM rates "
                    "WHERE rowid <= (SELECT MAX(rowid) FROM rates) - ?",
                    (self._max_entries,),
                )
        except sqlite3.Error as error:
            logger.warning(
                "shared_cache_write_failed", extra={"reason": type(error).__name__}
            )
