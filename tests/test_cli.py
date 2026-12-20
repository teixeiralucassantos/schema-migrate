"""The CLI, and the library against a real SQLite database."""

from __future__ import annotations

import sqlite3

import pytest

from schema_migrate import Migrator, load_migrations
from schema_migrate.cli import main

FILES = {
    "001_create_users.sql": """-- up
CREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT NOT NULL);
-- down
DROP TABLE users;
""",
    "002_add_email.sql": """-- up
ALTER TABLE users ADD COLUMN email TEXT;
CREATE INDEX idx_users_email ON users (email);
-- down
DROP INDEX idx_users_email;
ALTER TABLE users DROP COLUMN email;
""",
    "003_seed.sql": """-- up
INSERT INTO users (name, email) VALUES ('ana', 'ana@example.test');
INSERT INTO users (name, email) VALUES ('bruno', 'bruno@example.test');
-- down
DELETE FROM users WHERE name IN ('ana', 'bruno');
""",
}


@pytest.fixture
def project(tmp_path):
    folder = tmp_path / "migrations"
    folder.mkdir()
    for name, content in FILES.items():
        (folder / name).write_text(content, encoding="utf-8")
    return folder


class TestAgainstRealSQLite:
    """Unit tests use a double; these prove the SQL actually runs."""

    @pytest.fixture
    def database(self, tmp_path):
        connection = sqlite3.connect(tmp_path / "app.db")
        yield connection
        connection.close()

    def test_a_full_upgrade_builds_the_schema(self, project, database):
        migrator = Migrator(database, load_migrations(project))
        result = migrator.upgrade()

        assert result.ok, result.report()
        columns = {row[1] for row in database.execute("PRAGMA table_info(users)")}
        assert columns == {"id", "name", "email"}

    def test_the_data_arrives(self, project, database):
        Migrator(database, load_migrations(project)).upgrade()
        names = [row[0] for row in database.execute("SELECT name FROM users ORDER BY name")]
        assert names == ["ana", "bruno"]

    def test_the_ledger_survives_a_reconnect(self, project, tmp_path):
        path = tmp_path / "app.db"
        first = sqlite3.connect(path)
        Migrator(first, load_migrations(project)).upgrade()
        first.close()

        second = sqlite3.connect(path)
        migrator = Migrator(second, load_migrations(project))
        assert migrator.pending() == []
        assert sorted(migrator.applied()) == ["001", "002", "003"]
        second.close()

    def test_a_downgrade_removes_the_rows(self, project, database):
        migrator = Migrator(database, load_migrations(project))
        migrator.upgrade()
        migrator.downgrade()
        count = database.execute("SELECT COUNT(*) FROM users").fetchone()[0]
        assert count == 0

    def test_a_full_round_trip_drops_the_table(self, project, database):
        migrator = Migrator(database, load_migrations(project))
        migrator.upgrade()
        result = migrator.downgrade(steps=3)

        assert result.ok, result.report()
        tables = {
            row[0]
            for row in database.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        assert "users" not in tables
        assert migrator.applied() == {}

    def test_a_broken_migration_leaves_the_schema_usable(self, project, database):
        (project / "004_broken.sql").write_text(
            "-- up\nALTER TABLE nonexistent ADD COLUMN c INT;\n", encoding="utf-8"
        )
        migrator = Migrator(database, load_migrations(project))
        result = migrator.upgrade()

        assert not result.ok
        assert result.failed.version == "004"
        # The three good ones are applied and the table still works.
        assert sorted(migrator.applied()) == ["001", "002", "003"]
        assert database.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 2

    def test_statements_inside_a_string_are_not_split(self, project, database):
        (project / "004_odd.sql").write_text(
            "-- up\nINSERT INTO users (name, email) VALUES ('semi;colon', 'x@y.test');\n",
            encoding="utf-8",
        )
        migrator = Migrator(database, load_migrations(project))
        assert migrator.upgrade().ok
        stored = database.execute(
            "SELECT name FROM users WHERE email = 'x@y.test'"
        ).fetchone()[0]
        assert stored == "semi;colon"


class TestCLI:
    def run(self, project, database, *args):
        return main(["-d", str(project), "--database", str(database), *args])

    def test_status_lists_pending(self, project, tmp_path, capsys):
        assert self.run(project, tmp_path / "a.db", "status") == 0
        assert "3 pending" in capsys.readouterr().out

    def test_up_applies(self, project, tmp_path, capsys):
        assert self.run(project, tmp_path / "a.db", "up") == 0
        assert "applied 3 migration(s)" in capsys.readouterr().out

    def test_status_after_up(self, project, tmp_path, capsys):
        database = tmp_path / "a.db"
        self.run(project, database, "up")
        capsys.readouterr()
        self.run(project, database, "status")
        assert "0 pending" in capsys.readouterr().out

    def test_dry_run_prints_sql_and_changes_nothing(self, project, tmp_path, capsys):
        database = tmp_path / "a.db"
        self.run(project, database, "up", "--dry-run")
        output = capsys.readouterr().out
        assert "CREATE TABLE users" in output and "would apply" in output

        self.run(project, database, "status")
        assert "3 pending" in capsys.readouterr().out

    def test_steps_limits(self, project, tmp_path, capsys):
        self.run(project, tmp_path / "a.db", "up", "--steps", "1")
        assert "applied 1 migration(s)" in capsys.readouterr().out

    def test_target_limits(self, project, tmp_path, capsys):
        self.run(project, tmp_path / "a.db", "up", "--target", "002")
        assert "applied 2 migration(s)" in capsys.readouterr().out

    def test_down_reverts_one(self, project, tmp_path, capsys):
        database = tmp_path / "a.db"
        self.run(project, database, "up")
        capsys.readouterr()
        assert self.run(project, database, "down") == 0
        output = capsys.readouterr().out
        assert "003_seed" in output and output.startswith("reverted")

    def test_verify_passes_on_a_clean_set(self, project, tmp_path, capsys):
        assert self.run(project, tmp_path / "a.db", "verify") == 0
        assert "consistent" in capsys.readouterr().out

    def test_verify_fails_on_an_edited_file(self, project, tmp_path, capsys):
        database = tmp_path / "a.db"
        self.run(project, database, "up")
        (project / "001_create_users.sql").write_text(
            "-- up\nCREATE TABLE users (id INTEGER PRIMARY KEY, name TEXT, extra INT);\n",
            encoding="utf-8",
        )
        capsys.readouterr()
        assert self.run(project, database, "verify") == 1
        assert "file changed" in capsys.readouterr().err

    def test_up_refuses_an_edited_file(self, project, tmp_path, capsys):
        database = tmp_path / "a.db"
        self.run(project, database, "up", "--steps", "1")
        (project / "001_create_users.sql").write_text(
            "-- up\nCREATE TABLE users (id INTEGER PRIMARY KEY, extra INT);\n",
            encoding="utf-8",
        )
        capsys.readouterr()
        assert self.run(project, database, "up") == 2
        assert "refusing to migrate" in capsys.readouterr().err

    def test_a_bad_filename_exits_two(self, project, tmp_path, capsys):
        (project / "oops.sql").write_text("SELECT 1;", encoding="utf-8")
        assert self.run(project, tmp_path / "a.db", "status") == 2
        assert "expected a name like" in capsys.readouterr().err

    def test_new_creates_the_next_file(self, project, tmp_path, capsys):
        assert self.run(project, tmp_path / "a.db", "new", "add_phone") == 0
        assert (project / "004_add_phone.sql").is_file()
        assert "created" in capsys.readouterr().out

    def test_a_new_file_has_both_sections(self, project, tmp_path):
        self.run(project, tmp_path / "a.db", "new", "add_phone")
        content = (project / "004_add_phone.sql").read_text(encoding="utf-8")
        assert "-- up" in content and "-- down" in content

    def test_new_in_an_empty_directory(self, tmp_path, capsys):
        folder = tmp_path / "fresh"
        assert main(["-d", str(folder), "new", "first"]) == 0
        assert (folder / "001_first.sql").is_file()

    def test_stamp_records_without_running(self, project, tmp_path, capsys):
        database = tmp_path / "a.db"
        assert self.run(project, database, "stamp", "002") == 0
        capsys.readouterr()
        self.run(project, database, "status")
        assert "1 pending" in capsys.readouterr().out

    def test_a_failing_migration_exits_one(self, project, tmp_path, capsys):
        (project / "004_broken.sql").write_text(
            "-- up\nALTER TABLE nonexistent ADD COLUMN c INT;\n", encoding="utf-8"
        )
        assert self.run(project, tmp_path / "a.db", "up") == 1
        assert "004_broken" in capsys.readouterr().out
