import pytest

from schema_migrate import Migration, MigrationError, Migrator, State

from doubles import FakeConnection


def build(*specs) -> list[Migration]:
    """(version, name, up, down) tuples into migrations."""
    return [
        Migration(version=v, name=n, up=u, down=d)
        for v, n, u, d in specs
    ]


THREE = build(
    ("001", "create_users", "CREATE TABLE users (id INT)", "DROP TABLE users"),
    ("002", "add_email", "ALTER TABLE users ADD COLUMN email TEXT",
     "ALTER TABLE users DROP COLUMN email"),
    ("003", "add_index", "CREATE INDEX idx ON users (email)", "DROP INDEX idx"),
)


class TestLedger:
    def test_the_table_name_is_validated(self, connection):
        """It is interpolated into DDL; a parameter cannot bind an identifier."""
        with pytest.raises(ValueError, match="invalid table name"):
            Migrator(connection, THREE, table="users; DROP TABLE x")

    def test_a_plain_name_is_accepted(self, connection):
        assert Migrator(connection, THREE, table="my_migrations").table == "my_migrations"

    def test_the_table_is_created_on_demand(self, connection):
        Migrator(connection, THREE).applied()
        assert any("CREATE TABLE IF NOT EXISTS" in sql for sql in connection.executed)

    def test_nothing_is_applied_initially(self, connection):
        assert Migrator(connection, THREE).applied() == {}

    def test_applying_records_the_checksum(self, connection):
        migrator = Migrator(connection, THREE)
        migrator.upgrade(steps=1)
        record = migrator.applied()["001"]
        assert record.checksum == THREE[0].checksum
        assert record.name == "create_users"


class TestUpgrade:
    def test_applies_everything_pending(self, connection):
        result = Migrator(connection, THREE).upgrade()
        assert len(result.applied) == 3
        assert result.ok

    def test_applies_in_version_order(self, connection):
        Migrator(connection, THREE).upgrade()
        statements = connection.schema_statements()
        assert "CREATE TABLE users" in statements[0]
        assert "ADD COLUMN email" in statements[1]

    def test_registration_order_does_not_matter(self, connection):
        migrator = Migrator(connection, list(reversed(THREE)))
        migrator.upgrade()
        assert "CREATE TABLE users" in connection.schema_statements()[0]

    def test_a_second_run_does_nothing(self, connection):
        migrator = Migrator(connection, THREE)
        migrator.upgrade()
        again = migrator.upgrade()
        assert again.steps == [] and "up to date" in again.report()

    def test_steps_limits_the_run(self, connection):
        result = Migrator(connection, THREE).upgrade(steps=2)
        assert [s.version for s in result.applied] == ["001", "002"]

    def test_zero_steps_is_refused(self, connection):
        with pytest.raises(ValueError, match="at least 1"):
            Migrator(connection, THREE).upgrade(steps=0)

    def test_target_stops_at_a_version(self, connection):
        result = Migrator(connection, THREE).upgrade(target="002")
        assert [s.version for s in result.applied] == ["001", "002"]

    def test_the_target_itself_is_applied(self, connection):
        result = Migrator(connection, THREE).upgrade(target="001")
        assert [s.version for s in result.applied] == ["001"]

    def test_each_statement_is_counted(self, connection):
        migrations = build(("001", "two", "SELECT 1; SELECT 2", ""))
        result = Migrator(connection, migrations).upgrade()
        assert result.applied[0].statements == 2

    def test_a_multi_statement_migration_runs_each(self, connection):
        migrations = build(("001", "two", "CREATE TABLE a (x INT); CREATE TABLE b (y INT)", ""))
        Migrator(connection, migrations).upgrade()
        assert len(connection.schema_statements()) == 2


class TestFailure:
    def test_a_failure_is_reported_not_raised(self):
        connection = FakeConnection(fail_on="ADD COLUMN email")
        result = Migrator(connection, THREE).upgrade()
        assert not result.ok
        assert result.failed.version == "002"

    def test_a_failure_rolls_back(self):
        connection = FakeConnection(fail_on="ADD COLUMN email")
        Migrator(connection, THREE).upgrade()
        assert connection.rolled_back == 1

    def test_a_failure_stops_the_run(self):
        """Continuing would apply migrations whose assumptions the failed one
        was supposed to establish."""
        connection = FakeConnection(fail_on="ADD COLUMN email")
        result = Migrator(connection, THREE).upgrade()
        assert "003" not in [s.version for s in result.steps]

    def test_the_failed_migration_is_not_recorded(self):
        connection = FakeConnection(fail_on="ADD COLUMN email")
        migrator = Migrator(connection, THREE)
        migrator.upgrade()
        assert "002" not in migrator.applied()

    def test_earlier_migrations_stay_applied(self):
        connection = FakeConnection(fail_on="ADD COLUMN email")
        migrator = Migrator(connection, THREE)
        migrator.upgrade()
        assert "001" in migrator.applied()

    def test_retrying_resumes_from_the_failure(self):
        connection = FakeConnection(fail_on="ADD COLUMN email")
        migrator = Migrator(connection, THREE)
        migrator.upgrade()
        connection.fail_on = None
        result = migrator.upgrade()
        assert [s.version for s in result.applied] == ["002", "003"]

    def test_the_report_names_the_error(self):
        connection = FakeConnection(fail_on="ADD COLUMN email")
        result = Migrator(connection, THREE).upgrade()
        assert "simulated failure" in result.report()


class TestDryRun:
    def test_executes_nothing(self, connection):
        Migrator(connection, THREE).upgrade(dry_run=True)
        assert connection.schema_statements() == []

    def test_records_nothing(self, connection):
        migrator = Migrator(connection, THREE)
        migrator.upgrade(dry_run=True)
        assert migrator.applied() == {}

    def test_collects_the_sql_that_would_run(self, connection):
        result = Migrator(connection, THREE).upgrade(dry_run=True)
        assert len(result.executed_sql) == 3
        assert "CREATE TABLE users" in result.executed_sql[0]

    def test_the_report_says_would(self, connection):
        result = Migrator(connection, THREE).upgrade(dry_run=True)
        assert result.report().startswith("would apply")

    def test_a_real_run_says_applied(self, connection):
        result = Migrator(connection, THREE).upgrade()
        assert result.report().startswith("applied")


class TestDowngrade:
    @pytest.fixture
    def migrator(self, connection):
        migrator = Migrator(connection, THREE)
        migrator.upgrade()
        return migrator

    def test_the_report_says_reverted_not_applied(self, migrator):
        """A downgrade reporting 'applied' reads as the opposite of what it did."""
        report = migrator.downgrade().report()
        assert report.startswith("reverted") and "applied" not in report

    def test_a_dry_run_downgrade_says_would_revert(self, migrator):
        assert migrator.downgrade(dry_run=True).report().startswith("would revert")

    def test_reverts_one_by_default(self, migrator):
        """Reverting everything by accident is the one mistake to make hard."""
        result = migrator.downgrade()
        assert [s.version for s in result.applied] == ["003"]

    def test_reverts_newest_first(self, migrator):
        result = migrator.downgrade(steps=3)
        assert [s.version for s in result.applied] == ["003", "002", "001"]

    def test_runs_the_down_sql(self, migrator, connection):
        migrator.downgrade()
        assert "DROP INDEX idx" in connection.schema_statements()[-1]

    def test_the_ledger_entry_is_removed(self, migrator):
        migrator.downgrade()
        assert "003" not in migrator.applied()

    def test_target_reverts_down_to_a_version(self, migrator):
        result = migrator.downgrade(target="001")
        assert [s.version for s in result.applied] == ["003", "002"]

    def test_the_target_itself_is_kept(self, migrator):
        migrator.downgrade(target="001")
        assert "001" in migrator.applied()

    def test_zero_steps_is_refused(self, migrator):
        with pytest.raises(ValueError, match="at least 1"):
            migrator.downgrade(steps=0)

    def test_an_irreversible_migration_stops_the_run(self, connection):
        migrations = build(
            ("001", "a", "SELECT 1", "SELECT 2"),
            ("002", "oneway", "UPDATE t SET c = 1", ""),
        )
        migrator = Migrator(connection, migrations)
        migrator.upgrade()
        result = migrator.downgrade(steps=2)
        assert not result.ok
        assert "cannot be reverted" in result.failed.error
        assert "001" in migrator.applied()

    def test_a_dry_run_executes_nothing(self, migrator, connection):
        before = len(connection.schema_statements())
        migrator.downgrade(dry_run=True)
        assert len(connection.schema_statements()) == before

    def test_reverting_nothing_applied_does_nothing(self, connection):
        assert Migrator(connection, THREE).downgrade().steps == []


class TestStatus:
    def test_everything_starts_pending(self, connection):
        rows = Migrator(connection, THREE).status()
        assert all(state is State.PENDING for _, state, _ in rows)

    def test_applied_migrations_are_marked(self, connection):
        migrator = Migrator(connection, THREE)
        migrator.upgrade(steps=1)
        states = dict((identifier, state) for identifier, state, _ in migrator.status())
        assert states["001_create_users"] is State.APPLIED
        assert states["002_add_email"] is State.PENDING

    def test_an_edited_file_is_marked_modified(self, connection):
        migrator = Migrator(connection, THREE)
        migrator.upgrade(steps=1)

        edited = [Migration("001", "create_users", "CREATE TABLE users (id BIGINT)", "DROP TABLE users")]
        after = Migrator(connection, edited)
        assert after.status()[0][1] is State.MODIFIED

    def test_a_deleted_file_is_marked_missing(self, connection):
        migrator = Migrator(connection, THREE)
        migrator.upgrade()
        after = Migrator(connection, THREE[:2])
        states = dict((identifier, state) for identifier, state, _ in after.status())
        assert states["003_add_index"] is State.MISSING

    def test_pending_lists_only_unapplied(self, connection):
        migrator = Migrator(connection, THREE)
        migrator.upgrade(steps=1)
        assert [m.version for m in migrator.pending()] == ["002", "003"]

    def test_format_status_counts_pending(self, connection):
        assert "3 migration(s), 3 pending" in Migrator(connection, THREE).format_status()

    def test_format_status_with_nothing(self, connection):
        assert Migrator(connection, []).format_status() == "no migrations found"


class TestVerify:
    def test_a_clean_set_has_no_problems(self, connection):
        assert Migrator(connection, THREE).verify() == []

    def test_a_modified_migration_is_a_problem(self, connection):
        """Two environments holding different schemas under the same version is
        not something a later migration can fix."""
        migrator = Migrator(connection, THREE)
        migrator.upgrade(steps=1)
        edited = [Migration("001", "create_users", "CREATE TABLE users (id BIGINT)", "")]
        assert Migrator(connection, edited).verify()

    def test_modification_can_be_tolerated_deliberately(self, connection):
        migrator = Migrator(connection, THREE)
        migrator.upgrade(steps=1)
        edited = [Migration("001", "create_users", "CREATE TABLE users (id BIGINT)", "")]
        assert Migrator(connection, edited, allow_modified=True).verify() == []

    def test_a_missing_migration_is_a_problem(self, connection):
        migrator = Migrator(connection, THREE)
        migrator.upgrade()
        assert Migrator(connection, THREE[:2]).verify()

    def test_a_migration_numbered_below_an_applied_one_is_a_problem(self, connection):
        """A merge of two branches leaves one that every future run skips."""
        migrator = Migrator(connection, THREE)
        migrator.upgrade()
        with_late_arrival = [*THREE, Migration("002a", "from_a_branch", "SELECT 1", "")]
        problems = Migrator(connection, with_late_arrival).verify()
        assert any("numbered below" in p for p in problems)

    def test_upgrade_refuses_when_verification_fails(self, connection):
        migrator = Migrator(connection, THREE)
        migrator.upgrade(steps=1)
        edited = [Migration("001", "create_users", "CREATE TABLE users (id BIGINT)", "")]
        with pytest.raises(MigrationError, match="refusing to migrate"):
            Migrator(connection, edited).upgrade()

    def test_verification_can_be_skipped(self, connection):
        migrator = Migrator(connection, THREE)
        migrator.upgrade(steps=1)
        edited = [
            Migration("001", "create_users", "CREATE TABLE users (id BIGINT)", ""),
            Migration("002", "add_email", "ALTER TABLE users ADD COLUMN email TEXT", ""),
        ]
        result = Migrator(connection, edited).upgrade(verify=False)
        assert result.ok


class TestStamp:
    def test_records_without_running(self, connection):
        migrator = Migrator(connection, THREE)
        migrator.stamp("002")
        assert connection.schema_statements() == []
        assert sorted(migrator.applied()) == ["001", "002"]

    def test_stamping_makes_them_not_pending(self, connection):
        migrator = Migrator(connection, THREE)
        migrator.stamp("002")
        assert [m.version for m in migrator.pending()] == ["003"]

    def test_stamping_twice_is_harmless(self, connection):
        migrator = Migrator(connection, THREE)
        migrator.stamp("002")
        migrator.stamp("002")
        assert sorted(migrator.applied()) == ["001", "002"]

    def test_upgrade_after_stamping_runs_only_the_rest(self, connection):
        migrator = Migrator(connection, THREE)
        migrator.stamp("002")
        result = migrator.upgrade()
        assert [s.version for s in result.applied] == ["003"]
