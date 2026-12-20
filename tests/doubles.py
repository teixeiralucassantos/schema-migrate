"""A database double, so the suite needs no engine and no network."""

from __future__ import annotations

import re
from dataclasses import dataclass, field


class FakeCursor:
    def __init__(self, rows: list[tuple]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple]:
        return self._rows


@dataclass
class FakeConnection:
    """Records every statement and keeps a ledger, with optional failures.

    Only the ledger table is modelled; schema statements are recorded, not
    interpreted, which is enough to test ordering, recording and rollback.
    """

    fail_on: str | None = None
    executed: list[str] = field(default_factory=list)
    committed: int = 0
    rolled_back: int = 0
    ledger: dict[str, tuple] = field(default_factory=dict)
    #: Statements recorded but not yet committed.
    _uncommitted: list[str] = field(default_factory=list)
    _pending_ledger: dict[str, tuple] = field(default_factory=dict)
    _pending_removals: list[str] = field(default_factory=list)

    def execute(self, sql: str, parameters=()):
        if self.fail_on and re.search(self.fail_on, sql, re.IGNORECASE):
            raise RuntimeError(f"simulated failure on {self.fail_on}")

        self.executed.append(sql)
        self._uncommitted.append(sql)
        stripped = sql.strip().upper()

        if stripped.startswith("CREATE TABLE IF NOT EXISTS"):
            return FakeCursor([])
        if stripped.startswith("SELECT"):
            return FakeCursor([self.ledger[v] for v in sorted(self.ledger)])
        if stripped.startswith("INSERT INTO"):
            self._pending_ledger[parameters[0]] = tuple(parameters)
            return FakeCursor([])
        if stripped.startswith("DELETE FROM"):
            self._pending_removals.append(parameters[0])
            return FakeCursor([])
        return FakeCursor([])

    def commit(self) -> None:
        self.committed += 1
        self.ledger.update(self._pending_ledger)
        for version in self._pending_removals:
            self.ledger.pop(version, None)
        self._pending_ledger.clear()
        self._pending_removals.clear()
        self._uncommitted.clear()

    def rollback(self) -> None:
        self.rolled_back += 1
        self._pending_ledger.clear()
        self._pending_removals.clear()
        self._uncommitted.clear()

    # -- assertions helpers ------------------------------------------------
    def schema_statements(self) -> list[str]:
        """Only the migration SQL, not the ledger bookkeeping."""
        return [
            sql
            for sql in self.executed
            if not re.match(
                r"\s*(?:CREATE TABLE IF NOT EXISTS|SELECT version|INSERT INTO|DELETE FROM)",
                sql,
                re.IGNORECASE,
            )
        ]


