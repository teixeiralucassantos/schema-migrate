"""schema-migrate: versioned database migrations with checksums and dry-run."""

from .cli import main
from .migration import (
    Migration,
    MigrationError,
    load_migrations,
    next_version,
    parse_migration,
    split_statements,
)
from .runner import (
    DEFAULT_TABLE,
    AppliedMigration,
    Connection,
    Migrator,
    RunResult,
    State,
    Step,
)

__version__ = "0.1.0"

__all__ = [
    "DEFAULT_TABLE",
    "AppliedMigration",
    "Connection",
    "Migration",
    "MigrationError",
    "Migrator",
    "RunResult",
    "State",
    "Step",
    "load_migrations",
    "main",
    "next_version",
    "parse_migration",
    "split_statements",
]
