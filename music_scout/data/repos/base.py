"""Shared SQLite connection, nested-savepoint transaction, and chunked-query helper.

Layer 2 — wraps ``music_scout.db.open_music_scout_db``.
"""
from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from music_scout.core import domain
from music_scout.infra.db import open_music_scout_db


class StateDB:
    """Single owner of a Music Scout SQLite connection and transaction depth."""

    def __init__(self, db_path: Path) -> None:
        self.conn: sqlite3.Connection = open_music_scout_db(db_path)
        # Autocommit: a write outside ``transaction()`` commits at once, and a
        # transaction is open only inside ``transaction()``. With Python's
        # implicit transactions a mutator's failed second write left its first
        # pending, for the next transaction to commit along with its own.
        self.conn.isolation_level = None
        self._tx_depth = 0

    def execute(self, sql: str, params: Any = ()) -> sqlite3.Cursor:
        return self.conn.execute(sql, params)

    def close(self) -> None:
        self.conn.close()

    def chunked_count(self, sql_template: str, values: Iterable[Any]) -> int:
        total = 0
        for batch in domain.chunked(values, 400):
            ph = ",".join("?" * len(batch))
            total += self.conn.execute(
                sql_template.format(ph=ph), batch
            ).fetchone()[0]
        return total

    def chunked_rows(self, sql_template: str, values: Iterable[Any]) -> Iterator[sqlite3.Row]:
        for batch in domain.chunked(values, 400):
            ph = ",".join("?" * len(batch))
            yield from self.conn.execute(sql_template.format(ph=ph), batch)

    def chunked_exec(
        self, sql_template: str, prefix_args: tuple[Any, ...], values: Iterable[Any]
    ) -> int:
        changed = 0
        for batch in domain.chunked(values, 400):
            ph = ",".join("?" * len(batch))
            cur = self.conn.execute(
                sql_template.format(ph=ph), [*prefix_args, *batch]
            )
            changed += cur.rowcount
        return changed

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Batch multiple mutator calls into a single SQLite transaction.

        The outermost level takes the write lock up front: in WAL mode a deferred
        transaction that reads and then writes fails at once with "database is locked"
        (ignoring ``busy_timeout``) if another connection committed in between.
        """
        if self._tx_depth == 0:
            self.conn.execute("BEGIN IMMEDIATE")
            self._tx_depth += 1
            try:
                yield
            except BaseException:
                self._tx_depth -= 1
                self.conn.rollback()
                raise
            else:
                self._tx_depth -= 1
                self.conn.commit()
        else:
            sp = f"sp_{self._tx_depth}"
            self.conn.execute(f"SAVEPOINT {sp}")
            self._tx_depth += 1
            try:
                yield
            except BaseException:
                self._tx_depth -= 1
                self.conn.execute(f"ROLLBACK TO SAVEPOINT {sp}")
                self.conn.execute(f"RELEASE SAVEPOINT {sp}")
                raise
            else:
                self._tx_depth -= 1
                self.conn.execute(f"RELEASE SAVEPOINT {sp}")


__all__ = ["StateDB"]
