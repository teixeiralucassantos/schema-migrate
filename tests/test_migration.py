import pytest

from schema_migrate import (
    Migration,
    MigrationError,
    load_migrations,
    next_version,
    parse_migration,
    split_statements,
)


class TestSplitStatements:
    def test_splits_on_semicolons(self):
        assert split_statements("CREATE TABLE a (x INT); CREATE TABLE b (y INT)") == [
            "CREATE TABLE a (x INT)",
            "CREATE TABLE b (y INT)",
        ]

    def test_a_single_statement_needs_no_terminator(self):
        assert split_statements("SELECT 1") == ["SELECT 1"]

    def test_a_trailing_semicolon_makes_no_empty_statement(self):
        assert split_statements("SELECT 1;") == ["SELECT 1"]

    def test_a_semicolon_in_a_string_does_not_split(self):
        """The common break: splitting on a bare ';' corrupts the SQL."""
        sql = "INSERT INTO t VALUES ('a;b')"
        assert split_statements(sql) == [sql]

    def test_a_doubled_quote_is_escaped_not_a_terminator(self):
        sql = "INSERT INTO t VALUES ('it''s; fine')"
        assert split_statements(sql) == [sql]

    def test_a_semicolon_in_a_line_comment_does_not_split(self):
        statements = split_statements("SELECT 1 -- a; comment\n; SELECT 2")
        assert len(statements) == 2

    def test_a_semicolon_in_a_block_comment_does_not_split(self):
        statements = split_statements("SELECT 1 /* a; comment */; SELECT 2")
        assert len(statements) == 2

    def test_a_dollar_quoted_body_is_one_statement(self):
        sql = """CREATE FUNCTION f() RETURNS void AS $$
        BEGIN
            INSERT INTO t VALUES (1);
            INSERT INTO t VALUES (2);
        END;
        $$ LANGUAGE plpgsql"""
        assert len(split_statements(sql)) == 1

    def test_a_tagged_dollar_quote_is_one_statement(self):
        sql = "SELECT $body$ a; b; c $body$"
        assert len(split_statements(sql)) == 1

    def test_a_comment_only_statement_is_dropped(self):
        assert split_statements("SELECT 1; -- just a note\n") == ["SELECT 1"]

    def test_a_double_quoted_identifier_with_a_semicolon(self):
        sql = 'SELECT "odd;name" FROM t'
        assert split_statements(sql) == [sql]

    def test_empty_input(self):
        assert split_statements("") == []

    def test_whitespace_only_input(self):
        assert split_statements("   \n\n  ") == []


class TestMigration:
    def test_requires_a_version(self):
        with pytest.raises(MigrationError, match="must have a version"):
            Migration(version="", name="x", up="SELECT 1")

    def test_requires_an_up_section(self):
        with pytest.raises(MigrationError, match="up section is empty"):
            Migration(version="001", name="x", up="   ")

    def test_identifier_joins_version_and_name(self):
        assert Migration("001", "create_users", "SELECT 1").identifier == "001_create_users"

    def test_without_a_down_it_is_irreversible(self):
        assert not Migration("001", "x", "SELECT 1").reversible

    def test_with_a_down_it_is_reversible(self):
        assert Migration("001", "x", "SELECT 1", "SELECT 2").reversible

    def test_a_whitespace_down_is_not_reversible(self):
        assert not Migration("001", "x", "SELECT 1", "   \n ").reversible


class TestChecksum:
    def test_is_stable(self):
        a = Migration("001", "x", "CREATE TABLE t (id INT)")
        b = Migration("001", "x", "CREATE TABLE t (id INT)")
        assert a.checksum == b.checksum

    def test_ignores_reformatting(self):
        """Flagging a reformatted file as tampered with trains people to ignore
        the warning that matters."""
        a = Migration("001", "x", "CREATE TABLE t (id INT)")
        b = Migration("001", "x", "CREATE   TABLE  t\n  (id INT)")
        assert a.checksum == b.checksum

    def test_ignores_case(self):
        a = Migration("001", "x", "create table t (id int)")
        b = Migration("001", "x", "CREATE TABLE T (ID INT)")
        assert a.checksum == b.checksum

    def test_detects_a_real_change(self):
        a = Migration("001", "x", "CREATE TABLE t (id INT)")
        b = Migration("001", "x", "CREATE TABLE t (id BIGINT)")
        assert a.checksum != b.checksum

    def test_the_down_section_does_not_affect_it(self):
        """Fixing a broken rollback must not look like schema tampering."""
        a = Migration("001", "x", "SELECT 1", "DROP TABLE t")
        b = Migration("001", "x", "SELECT 1", "DROP TABLE IF EXISTS t")
        assert a.checksum == b.checksum


class TestClassification:
    @pytest.mark.parametrize(
        "sql",
        ["CREATE INDEX CONCURRENTLY idx ON t (c)",
         "DROP INDEX CONCURRENTLY idx",
         "VACUUM ANALYZE t",
         "ALTER TYPE mood ADD VALUE 'happy'"],
    )
    def test_non_transactional_statements_are_detected(self, sql):
        assert not Migration("001", "x", sql).transactional

    def test_ordinary_ddl_is_transactional(self):
        assert Migration("001", "x", "CREATE INDEX idx ON t (c)").transactional

    @pytest.mark.parametrize(
        "sql",
        ["DROP TABLE users", "DROP COLUMN email", "TRUNCATE t", "DELETE FROM t WHERE x"],
    )
    def test_destructive_statements_are_detected(self, sql):
        assert Migration("001", "x", sql).destructive

    def test_an_additive_migration_is_not_destructive(self):
        assert not Migration("001", "x", "ALTER TABLE t ADD COLUMN c INT").destructive

    def test_describe_lists_the_marks(self):
        migration = Migration("001", "drop_old", "DROP TABLE old")
        description = migration.describe()
        assert "irreversible" in description and "destructive" in description

    def test_describe_is_plain_for_a_clean_migration(self):
        migration = Migration("001", "add_c", "ALTER TABLE t ADD COLUMN c INT", "ALTER TABLE t DROP COLUMN c")
        assert migration.describe() == "001_add_c"


class TestParseMigration:
    def test_splits_on_markers(self):
        content = """-- up
CREATE TABLE t (id INT);
-- down
DROP TABLE t;
"""
        migration = parse_migration(content, version="001", name="t")
        assert "CREATE TABLE" in migration.up
        assert "DROP TABLE" in migration.down

    def test_accepts_the_plus_form(self):
        content = "-- +up\nSELECT 1;\n-- +down\nSELECT 2;\n"
        migration = parse_migration(content, version="001", name="t")
        assert migration.reversible

    def test_accepts_the_migrate_form(self):
        content = "-- migrate up\nSELECT 1;\n-- migrate down\nSELECT 2;\n"
        migration = parse_migration(content, version="001", name="t")
        assert migration.reversible

    def test_is_case_insensitive(self):
        content = "-- UP\nSELECT 1;\n-- DOWN\nSELECT 2;\n"
        assert parse_migration(content, version="001", name="t").reversible

    def test_no_markers_means_all_up(self):
        """A one-way data fix is the common case and must not need ceremony."""
        migration = parse_migration("UPDATE t SET c = 1;", version="001", name="t")
        assert migration.up.startswith("UPDATE") and not migration.reversible

    def test_an_up_marker_alone_is_irreversible(self):
        migration = parse_migration("-- up\nSELECT 1;\n", version="001", name="t")
        assert not migration.reversible

    def test_an_inverted_order_is_refused(self):
        content = "-- down\nDROP TABLE t;\n-- up\nCREATE TABLE t (id INT);\n"
        with pytest.raises(MigrationError, match="precedes the up section"):
            parse_migration(content, version="001", name="t")

    def test_the_marker_line_is_not_part_of_the_sql(self):
        migration = parse_migration("-- up\nSELECT 1;\n", version="001", name="t")
        assert "up" not in migration.up.lower() or migration.up == "SELECT 1;"


class TestLoadMigrations:
    def write(self, folder, name, content):
        (folder / name).write_text(content, encoding="utf-8")

    def test_reads_and_sorts(self, tmp_path):
        self.write(tmp_path, "002_second.sql", "SELECT 2;")
        self.write(tmp_path, "001_first.sql", "SELECT 1;")
        versions = [m.version for m in load_migrations(tmp_path)]
        assert versions == ["001", "002"]

    def test_zero_padding_keeps_the_order(self, tmp_path):
        """Versions sort as strings, so '010' must be written with padding."""
        for name in ("001_a.sql", "002_b.sql", "010_c.sql"):
            self.write(tmp_path, name, "SELECT 1;")
        versions = [m.version for m in load_migrations(tmp_path)]
        assert versions == ["001", "002", "010"]

    def test_a_timestamp_version_is_accepted(self, tmp_path):
        self.write(tmp_path, "20240115_1200_add_index.sql", "SELECT 1;")
        migrations = load_migrations(tmp_path)
        assert migrations[0].version == "20240115_1200"

    def test_a_bad_filename_is_refused(self, tmp_path):
        self.write(tmp_path, "create_users.sql", "SELECT 1;")
        with pytest.raises(MigrationError, match="expected a name like"):
            load_migrations(tmp_path)

    def test_a_duplicate_version_is_refused(self, tmp_path):
        """Guessing which one was meant is how the wrong change gets applied."""
        self.write(tmp_path, "001_a.sql", "SELECT 1;")
        self.write(tmp_path, "001_b.sql", "SELECT 2;")
        with pytest.raises(MigrationError, match="duplicate version 001"):
            load_migrations(tmp_path)

    def test_non_sql_files_are_ignored(self, tmp_path):
        self.write(tmp_path, "001_a.sql", "SELECT 1;")
        self.write(tmp_path, "README.md", "notes")
        assert len(load_migrations(tmp_path)) == 1

    def test_an_empty_directory_is_fine(self, tmp_path):
        assert load_migrations(tmp_path) == []

    def test_a_missing_directory_raises(self, tmp_path):
        with pytest.raises(MigrationError, match="not a directory"):
            load_migrations(tmp_path / "nope")

    def test_the_path_is_recorded(self, tmp_path):
        self.write(tmp_path, "001_a.sql", "SELECT 1;")
        assert load_migrations(tmp_path)[0].path.name == "001_a.sql"


class TestNextVersion:
    def test_the_first_is_one(self):
        assert next_version([]) == "001"

    def test_follows_the_highest(self):
        migrations = [Migration("001", "a", "SELECT 1"), Migration("009", "b", "SELECT 1")]
        assert next_version(migrations) == "010"

    def test_width_is_configurable(self):
        assert next_version([], width=4) == "0001"

    def test_the_highest_wins_not_the_last(self):
        migrations = [Migration("005", "a", "SELECT 1"), Migration("002", "b", "SELECT 1")]
        assert next_version(migrations) == "006"
