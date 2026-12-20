# schema-migrate

Versioned SQL migrations with checksums, dry-run, rollback and a consistency
check that runs before anything touches the database.

## Problem

A migration tool is only interesting when something goes wrong:

- Someone edits a migration that has already been applied. Staging and
  production now hold different schemas under the same version number, and no
  later migration will reconcile them.
- Two branches merge and one brings migration `005` after `007` is already
  applied. Every future run skips it, silently.
- The tool splits SQL on `;` and corrupts a statement containing a semicolon in
  a string literal or a function body.
- A migration fails halfway and the tool keeps going, applying changes that
  depended on the failed one.
- `down` defaults to "everything", and someone reverts the whole schema.
- You want to see the SQL before it runs and there is no way to.

This handles all of them, in the standard library, against any DB-API
connection.

## Install

```bash
pip install -e ".[dev]"
```

Requires Python 3.10+. No runtime dependencies.

## Usage

A migration is a `.sql` file named `<version>_<name>.sql`:

```sql
-- migrations/002_add_email.sql
-- up
ALTER TABLE users ADD COLUMN email TEXT;
CREATE INDEX idx_users_email ON users (email);

-- down
DROP INDEX idx_users_email;
ALTER TABLE users DROP COLUMN email;
```

A file with no markers is all `up` and irreversible — the common case for a
one-way data fix, which should not need ceremony.

### Command line

```bash
schema-migrate -d migrations --database app.db status
```

```
001_create_users  pending
002_add_email     pending
003_seed          pending

3 migration(s), 3 pending
```

See the SQL before it runs:

```bash
schema-migrate -d migrations --database app.db up --dry-run
```

```
CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
ALTER TABLE users ADD COLUMN email TEXT;
CREATE INDEX idx_users_email ON users (email);
INSERT INTO users (name, email) VALUES ('ana', 'ana@example.test');

would apply 3 migration(s):
  + 001_create_users (1 statement(s))
  + 002_add_email (2 statement(s))
  + 003_seed (1 statement(s))
```

Then apply it:

```bash
schema-migrate -d migrations --database app.db up
```

```
applied 3 migration(s):
  + 001_create_users (1 statement(s))  5ms
  + 002_add_email (2 statement(s))  8ms
  + 003_seed (1 statement(s))  3ms
```

| Command | Does |
| ------- | ---- |
| `status` | What is applied, pending, modified or missing |
| `verify` | Exits 1 if the set is inconsistent — for CI |
| `up` | Applies pending migrations (`--target`, `--steps`, `--dry-run`) |
| `down` | Reverts, **one by default** (`--target`, `--steps`, `--dry-run`) |
| `new <name>` | Creates the next numbered file from a template |
| `stamp <version>` | Records as applied without running — for adoption |

Exit codes: `0` success, `1` a migration failed or verification found a
problem, `2` the migration set itself is broken.

### As a library

Any DB-API connection works — `sqlite3`, `psycopg`, `mysqlclient`, or a test
double. There is no adapter layer, because the DB-API subset used here is
`execute`, `commit` and `rollback`.

```python
import psycopg
from schema_migrate import Migrator, load_migrations

with psycopg.connect(DSN) as connection:
    migrator = Migrator(connection, load_migrations("migrations"))

    problems = migrator.verify()
    if problems:
        raise SystemExit("\n".join(problems))

    result = migrator.upgrade()
    print(result.report())
    if not result.ok:
        raise SystemExit(1)
```

Inspect without changing anything:

```python
migrator.pending()                 # [Migration(003_seed), ...]
migrator.status()                  # [(identifier, State, note), ...]
migrator.upgrade(dry_run=True)     # .executed_sql without executing it
```

Per-migration facts, useful for a review gate:

```python
migration.reversible      # has a down section
migration.transactional   # no CREATE INDEX CONCURRENTLY, VACUUM, ALTER TYPE
migration.destructive     # DROP TABLE/COLUMN, TRUNCATE, DELETE FROM
migration.checksum        # stable across reformatting
migration.describe()      # '004_drop_old  [irreversible, destructive]'
```

## Decisions worth knowing

**Checksums ignore whitespace and case.** Flagging a reformatted file as
tampered with trains people to ignore the warning that matters; comparing
nothing at all lets an applied migration be edited silently. The `down`
section is excluded, so fixing a broken rollback does not look like schema
tampering.

**Verification runs before migrating, not after.** A modified or missing
migration, or one numbered below an already-applied version, stops the run.
`allow_modified=True` and `--allow-modified` are the deliberate escape hatch.

**A failure stops the run.** Continuing would apply migrations whose
assumptions the failed one was supposed to establish. The successful ones stay
applied, so a retry resumes from the failure rather than replaying everything.

**`down` reverts one migration.** Reverting the whole schema by accident is
the one mistake a migration tool must make hard. `--steps` and `--target` are
explicit.

**An irreversible migration stops a downgrade** rather than being skipped. A
rollback that silently leaves one change in place is worse than a rollback
that refuses.

**SQL is split with a real scanner**, not on `;`. String literals, doubled
quotes, line and block comments, and `$$`-quoted function bodies all survive —
which is most of the interesting migrations.

**The ledger table name is validated**, because it is interpolated into DDL
and a bound parameter cannot carry an identifier.

**Versions sort as strings**, so `002` must be padded to sit before `010`.
`new` pads automatically; a duplicate version is refused rather than resolved,
since guessing which one was meant is how the wrong change gets applied.

**A downgrade reports "reverted", not "applied"** — a report saying the
opposite of what happened is a bug, found by running the demo.

## Architecture

| Module         | Responsibility                                                  |
| -------------- | --------------------------------------------------------------- |
| `migration.py` | Parsing files, splitting SQL, checksums, classification.             |
| `runner.py`    | The ledger, status, verification, upgrade, downgrade, stamp.          |
| `cli.py`       | Argument parsing, SQLite wiring, exit codes.                          |

```
src/schema_migrate/
    __init__.py  __main__.py  migration.py  runner.py  cli.py
tests/
    doubles.py  conftest.py  test_migration.py  test_runner.py  test_cli.py
```

## Tests

```bash
pytest
```

137 tests. The unit tests drive a recording connection double, so ordering,
recording, rollback and dry-run are checked without an engine. `test_cli.py`
then runs the same migrations against a **real SQLite database** and asserts
the schema and rows that result — including a failed migration leaving the
earlier ones applied and the table still queryable, and a semicolon inside a
string literal arriving intact.

They pin: a semicolon in a string, comment or `$$` body not splitting a
statement; a reformatted file keeping its checksum while a real change breaks
it; a `down`-only edit not breaking it; a migration numbered below an applied
one being caught; a failure stopping the run and rolling back; a retry
resuming from the failure; `down` defaulting to one; and an irreversible
migration stopping a downgrade.

## Known limitations

- **The CLI wires SQLite only**, because it is the only engine in the standard
  library. The library takes any DB-API connection, so Postgres or MySQL is a
  six-line script, not a fork.
- **Transactional DDL is the database's business.** Non-transactional
  statements are *detected* (`migration.transactional`) but the runner does not
  switch isolation levels or autocommit for them.
- **No locking.** Two deployers running `up` at the same time will both try.
  An advisory lock belongs in the wrapper script.
- **No branching or dependency graph.** Versions are a straight line; the
  branch-merge case is detected and reported, not merged.
- **No Python migrations.** SQL files only; a data backfill needing application
  code should run as its own script.
- **`down` is only as good as the SQL you wrote.** Nothing verifies that a
  `down` section actually reverses its `up`.
- **Timings are wall clock around the statements**, not server-side execution
  time.

## License

MIT — see [LICENSE](LICENSE).
