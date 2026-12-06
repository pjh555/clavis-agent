"""Small SQLite context adapter with explicit connection ownership."""
from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def sqlite_connection(path: str | Path, *, timeout: float = 5,
                      rows: bool = False) -> Iterator[sqlite3.Connection]:
    """Yield a transactional connection and always close it afterwards."""
    connection = sqlite3.connect(str(path), timeout=timeout)
    if rows:
        connection.row_factory = sqlite3.Row
    try:
        with connection:
            yield connection
    finally:
        connection.close()


@contextmanager
def transaction(target: str | Path | sqlite3.Connection, *, timeout: float = 5,
                rows: bool = False, immediate: bool = True
                ) -> Iterator[sqlite3.Connection]:
    """One commit boundary shared by EventStore, PlanStore and the UoW.

    Passing a path opens and closes a short-lived connection.  Passing an
    existing connection (EventStore's long-lived, lock-guarded connection)
    borrows it instead.  Either way the transaction is committed on success
    and rolled back on any exception, so a partial write cannot be observed.
    """
    owns = not isinstance(target, sqlite3.Connection)
    connection = (sqlite3.connect(str(target), timeout=timeout) if owns
                  else target)
    if owns and rows:
        connection.row_factory = sqlite3.Row
    try:
        connection.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
        try:
            yield connection
        except BaseException:
            connection.rollback()
            raise
        else:
            connection.commit()
    finally:
        if owns:
            connection.close()
