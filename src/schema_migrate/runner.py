"""Applying and reverting migrations against a database."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Protocol

from .migration import Migration, MigrationError

#: Where the applied-migration ledger lives.
DEFAULT_TABLE = "schema_migrations"


class Connection(Protocol):
    """The minimum a database driver must offer.

    Deliberately the DB-API subset every driver already has, so this works
    with sqlite3, psycopg, mysqlclient or a test double without an adapter.
    """

    def execute(self, sql: str, parameters: Sequence[Any] = ...) -> Any: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...


class State(str, Enum):
    PENDING = "pending"
    APPLIED = "applied"
    #: Applied, but the file has changed since.
    MODIFIED = "modified"
    #: Recorded as applied, but the file is gone.
    MISSING = "missing"


@dataclass(frozen=True)
class AppliedMigration:
    """A row from the ledger."""

    version: str
    name: str
    checksum: str
    applied_at: str
    duration_ms: int = 0


@dataclass(frozen=True)
class Step:
    """One migration's outcome in a run."""

    version: str
    name: str
    direction: str
    statements: int
    duration_ms: int = 0
    skipped: bool = False
    error: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.error is None and not self.skipped


@dataclass
class RunResult:
    """What a run did."""

    steps: list[Step] = field(default_factory=list)
    dry_run: bool = False
    executed_sql: list[str] = field(default_factory=list)

    @property
    def applied(self) -> list[Step]:
        return [s for s in self.steps if s.succeeded]

    @property
    def failed(self) -> Step | None:
        return next((s for s in self.steps if s.error), None)

    @property
    def ok(self) -> bool:
        return self.failed is None

    def report(self) -> str:
        if not self.steps:
            return "nothing to do; the database is up to date"
        # Say what actually happened: a downgrade reporting "applied" reads as
        # the opposite of what it did.
        reverting = any(step.direction == "down" for step in self.steps)
        verb = "revert" if reverting else "apply"
        prefix = f"would {verb}" if self.dry_run else (
            "reverted" if reverting else "applied"
        )
        lines = [f"{prefix} {len(self.applied)} migration(s):"]
        for step in self.steps:
            mark = "x" if step.error else ("-" if step.skipped else "+")
            timing = "" if self.dry_run else f"  {step.duration_ms}ms"
            lines.append(
                f"  {mark} {step.version}_{step.name} "
                f"({step.statements} statement(s)){timing}"
            )
            if step.error:
                lines.append(f"      {step.error}")
        return "\n".join(lines)


class Migrator:
    """Applies, reverts and reports on a set of migrations.

    Every method takes an explicit direction and bound, so nothing destructive
    happens because a default was convenient.
    """

    def __init__(
        self,
        connection: Connection,
        migrations: Sequence[Migration],
        *,
        table: str = DEFAULT_TABLE,
        allow_modified: bool = False,
    ) -> None:
        if not table.replace("_", "").isalnum():
            # The table name is interpolated into DDL, so it is validated here
            # rather than trusted; parameters cannot bind an identifier.
            raise ValueError(f"invalid table name: {table!r}")
        self.connection = connection
        self.migrations = sorted(migrations, key=lambda m: m.version)
        self.table = table
        self.allow_modified = allow_modified

    # -- the ledger -------------------------------------------------------
    def ensure_table(self) -> None:
        self.connection.execute(
            f"""
            CREATE TABLE IF NOT EXISTS {self.table} (
                version      TEXT PRIMARY KEY,
                name         TEXT NOT NULL,
                checksum     TEXT NOT NULL,
                applied_at   TEXT NOT NULL,
                duration_ms  INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        self.connection.commit()

    def applied(self) -> dict[str, AppliedMigration]:
        self.ensure_table()
        cursor = self.connection.execute(
            f"SELECT version, name, checksum, applied_at, duration_ms "
            f"FROM {self.table} ORDER BY version"
        )
        rows = cursor.fetchall() if hasattr(cursor, "fetchall") else []
        return {
            row[0]: AppliedMigration(
                version=row[0], name=row[1], checksum=row[2],
                applied_at=row[3], duration_ms=row[4],
            )
            for row in rows
        }

    def _record(self, migration: Migration, duration_ms: int) -> None:
        self.connection.execute(
            f"INSERT INTO {self.table} "
            f"(version, name, checksum, applied_at, duration_ms) VALUES (?, ?, ?, ?, ?)",
            (
                migration.version,
                migration.name,
                migration.checksum,
                datetime.now(timezone.utc).isoformat(timespec="seconds"),
                duration_ms,
            ),
        )

    def _forget(self, migration: Migration) -> None:
        self.connection.execute(
            f"DELETE FROM {self.table} WHERE version = ?", (migration.version,)
        )

    # -- inspection -------------------------------------------------------
    def status(self) -> list[tuple[str, State, str]]:
        """Every known version, its state and a note."""
        applied = self.applied()
        known = {m.version: m for m in self.migrations}
        rows: list[tuple[str, State, str]] = []

        for migration in self.migrations:
            record = applied.get(migration.version)
            if record is None:
                rows.append((migration.identifier, State.PENDING, ""))
            elif record.checksum != migration.checksum:
                rows.append(
                    (
                        migration.identifier,
                        State.MODIFIED,
                        f"file changed since it was applied on {record.applied_at}",
                    )
                )
            else:
                rows.append((migration.identifier, State.APPLIED, record.applied_at))

        for version, record in applied.items():
            if version not in known:
                rows.append(
                    (
                        f"{version}_{record.name}",
                        State.MISSING,
                        "recorded as applied but the file is gone",
                    )
                )

        return sorted(rows, key=lambda row: row[0])

    def pending(self) -> list[Migration]:
        applied = self.applied()
        return [m for m in self.migrations if m.version not in applied]

    def verify(self) -> list[str]:
        """Problems that should stop a deployment.

        A modified or missing migration means two environments can hold
        different schemas under the same version, which no later migration
        will fix.
        """
        problems: list[str] = []
        for identifier, state, note in self.status():
            if state is State.MODIFIED and not self.allow_modified:
                problems.append(f"{identifier}: {note}")
            elif state is State.MISSING:
                problems.append(f"{identifier}: {note}")

        applied = self.applied()
        if applied and self.migrations:
            highest_applied = max(applied)
            # A migration numbered below one already applied would be skipped
            # by every future run: a merge of two branches usually caused it.
            for migration in self.pending():
                if migration.version < highest_applied:
                    problems.append(
                        f"{migration.identifier}: numbered below the applied "
                        f"{highest_applied}; renumber it above"
                    )
        return problems

    # -- running ----------------------------------------------------------
    def _run_statements(self, statements: Sequence[str], result: RunResult) -> None:
        for statement in statements:
            result.executed_sql.append(statement)
            if not result.dry_run:
                self.connection.execute(statement)

    def upgrade(
        self,
        *,
        target: str | None = None,
        steps: int | None = None,
        dry_run: bool = False,
        verify: bool = True,
    ) -> RunResult:
        """Apply pending migrations up to ``target`` or for ``steps``."""
        if verify:
            problems = self.verify()
            if problems:
                raise MigrationError(
                    "refusing to migrate:\n  " + "\n  ".join(problems)
                )

        queue = self.pending()
        if target is not None:
            queue = [m for m in queue if m.version <= target]
        if steps is not None:
            if steps < 1:
                raise ValueError("steps must be at least 1")
            queue = queue[:steps]

        result = RunResult(dry_run=dry_run)
        for migration in queue:
            statements = migration.up_statements()
            started = datetime.now(timezone.utc)
            try:
                self._run_statements(statements, result)
                if not dry_run:
                    self._record(migration, 0)
                    self.connection.commit()
            except Exception as error:  # noqa: BLE001 - reported, not swallowed
                if not dry_run:
                    self.connection.rollback()
                result.steps.append(
                    Step(
                        version=migration.version,
                        name=migration.name,
                        direction="up",
                        statements=len(statements),
                        error=f"{type(error).__name__}: {error}",
                    )
                )
                # Stop at the first failure: continuing would apply migrations
                # whose assumptions the failed one was supposed to establish.
                break
            else:
                elapsed = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
                result.steps.append(
                    Step(
                        version=migration.version,
                        name=migration.name,
                        direction="up",
                        statements=len(statements),
                        duration_ms=elapsed,
                    )
                )
        return result

    def downgrade(
        self,
        *,
        target: str | None = None,
        steps: int = 1,
        dry_run: bool = False,
    ) -> RunResult:
        """Revert applied migrations, newest first.

        ``steps`` defaults to one: reverting everything by accident is the one
        mistake a migration tool must make hard.
        """
        if steps < 1:
            raise ValueError("steps must be at least 1")

        applied = self.applied()
        reversed_order = [m for m in reversed(self.migrations) if m.version in applied]
        if target is not None:
            reversed_order = [m for m in reversed_order if m.version > target]
        else:
            reversed_order = reversed_order[:steps]

        result = RunResult(dry_run=dry_run)
        for migration in reversed_order:
            if not migration.reversible:
                result.steps.append(
                    Step(
                        version=migration.version,
                        name=migration.name,
                        direction="down",
                        statements=0,
                        error="no down section; this migration cannot be reverted",
                    )
                )
                break

            statements = migration.down_statements()
            started = datetime.now(timezone.utc)
            try:
                self._run_statements(statements, result)
                if not dry_run:
                    self._forget(migration)
                    self.connection.commit()
            except Exception as error:  # noqa: BLE001 - reported, not swallowed
                if not dry_run:
                    self.connection.rollback()
                result.steps.append(
                    Step(
                        version=migration.version,
                        name=migration.name,
                        direction="down",
                        statements=len(statements),
                        error=f"{type(error).__name__}: {error}",
                    )
                )
                break
            else:
                elapsed = int((datetime.now(timezone.utc) - started).total_seconds() * 1000)
                result.steps.append(
                    Step(
                        version=migration.version,
                        name=migration.name,
                        direction="down",
                        statements=len(statements),
                        duration_ms=elapsed,
                    )
                )
        return result

    def stamp(self, version: str) -> None:
        """Record migrations up to ``version`` as applied without running them.

        For adopting this tool on a database whose schema already exists.
        """
        self.ensure_table()
        applied = self.applied()
        for migration in self.migrations:
            if migration.version <= version and migration.version not in applied:
                self._record(migration, 0)
        self.connection.commit()

    def format_status(self) -> str:
        rows = self.status()
        if not rows:
            return "no migrations found"
        width = max(len(identifier) for identifier, _, _ in rows)
        lines = []
        for identifier, state, note in rows:
            lines.append(f"{identifier:<{width}}  {state.value:<9} {note}".rstrip())
        pending = sum(1 for _, state, _ in rows if state is State.PENDING)
        lines.append("")
        lines.append(f"{len(rows)} migration(s), {pending} pending")
        return "\n".join(lines)
