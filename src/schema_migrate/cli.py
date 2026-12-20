"""Command-line interface: ``schema-migrate``."""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

from .migration import MigrationError, load_migrations, next_version
from .runner import DEFAULT_TABLE, Migrator

_TEMPLATE = """-- up
-- Write the change here.

-- down
-- Write the statements that undo it, or delete this section if it cannot
-- be undone.
"""


def _connect(database: str) -> sqlite3.Connection:
    """Open a SQLite database.

    SQLite is the only engine wired into the CLI because it is the only one in
    the standard library. The library itself takes any DB-API connection, so
    using Postgres means a six-line script, not a fork.
    """
    return sqlite3.connect(database)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="schema-migrate",
        description="Apply, revert and inspect versioned SQL migrations.",
    )
    parser.add_argument("-d", "--directory", default="migrations",
                        help="where the .sql files live (default: migrations)")
    parser.add_argument("--database", default=":memory:",
                        help="SQLite database file")
    parser.add_argument("--table", default=DEFAULT_TABLE,
                        help=f"ledger table (default: {DEFAULT_TABLE})")

    commands = parser.add_subparsers(dest="command", required=True)

    up = commands.add_parser("up", help="apply pending migrations")
    up.add_argument("--target", help="stop after this version")
    up.add_argument("--steps", type=int, help="apply at most this many")
    up.add_argument("--dry-run", action="store_true",
                    help="print the SQL instead of running it")
    up.add_argument("--allow-modified", action="store_true",
                    help="proceed even if an applied file has changed")

    down = commands.add_parser("down", help="revert applied migrations")
    down.add_argument("--target", help="revert down to this version, keeping it")
    down.add_argument("--steps", type=int, default=1,
                      help="how many to revert (default: 1)")
    down.add_argument("--dry-run", action="store_true")

    commands.add_parser("status", help="show what is applied and what is pending")
    commands.add_parser("verify", help="exit non-zero if the set is inconsistent")

    new = commands.add_parser("new", help="create an empty migration file")
    new.add_argument("name", help="e.g. create_users")

    stamp = commands.add_parser(
        "stamp", help="record migrations as applied without running them"
    )
    stamp.add_argument("version")

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.command == "new":
        directory = Path(args.directory)
        directory.mkdir(parents=True, exist_ok=True)
        existing = load_migrations(directory)
        path = directory / f"{next_version(existing)}_{args.name}.sql"
        if path.exists():
            print(f"already exists: {path}", file=sys.stderr)
            return 2
        path.write_text(_TEMPLATE, encoding="utf-8")
        print(f"created {path}")
        return 0

    try:
        migrations = load_migrations(args.directory)
    except MigrationError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2

    connection = _connect(args.database)
    migrator = Migrator(
        connection,
        migrations,
        table=args.table,
        allow_modified=getattr(args, "allow_modified", False),
    )

    try:
        if args.command == "status":
            print(migrator.format_status())
            return 0

        if args.command == "verify":
            problems = migrator.verify()
            if problems:
                print("inconsistent migration set:", file=sys.stderr)
                for problem in problems:
                    print(f"  {problem}", file=sys.stderr)
                return 1
            print("migration set is consistent")
            return 0

        if args.command == "stamp":
            migrator.stamp(args.version)
            print(f"stamped up to {args.version}")
            return 0

        if args.command == "up":
            result = migrator.upgrade(
                target=args.target, steps=args.steps, dry_run=args.dry_run
            )
        else:
            result = migrator.downgrade(
                target=args.target, steps=args.steps, dry_run=args.dry_run
            )
    except MigrationError as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    finally:
        connection.close()

    if args.dry_run and result.executed_sql:
        for statement in result.executed_sql:
            print(f"{statement};")
        print()

    print(result.report())
    return 0 if result.ok else 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
