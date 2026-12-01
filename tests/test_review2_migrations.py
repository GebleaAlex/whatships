"""Second review, the migration readers. Each test failed when it was written and says what should happen instead."""

from __future__ import annotations

from whatships.config import Config
from whatships.migrations import alembic, django, sql
from whatships.model import Migration, Operation
from whatships.report import build

from .conftest import Sandbox


def codes(operations: list[Operation]) -> list[str]:
    return [signal.code for operation in operations for signal in operation.signals]


def on_production(flow: Sandbox, files: dict[str, str | None]) -> None:
    flow.commit("base", files)
    for branch in ("stage", "main"):
        flow.checkout(branch)
        flow.git("merge", "-q", "develop")
    flow.checkout("develop")


def promoted(flow: Sandbox) -> list[Migration]:
    flow.checkout("stage")
    flow.git("merge", "-q", "develop")
    return build(flow.repo, "main", "stage", Config()).migrations


def all_codes(migrations: list[Migration]) -> list[str]:
    return [signal.code for migration in migrations for signal in migration.all_signals()]


# -- SQL files -------------------------------------------------------------------------------------------


def test_flyway_versions_run_in_the_order_of_their_numbers(flow: Sandbox) -> None:
    # V9 drops the sessions table production has; V10 creates a new one of the same name.
    # Today the files are read in the order of their paths, where "V10" comes before "V9": the
    # table counts as created by this promotion by the time V9 is read, and its DROP TABLE is
    # reported without any signal. The report says nothing needs a look.
    # Should: versions are compared as numbers (or a table is new only for the files after it).
    on_production(flow, {"db/migration/V1__init.sql": "CREATE TABLE sessions (id int);\n"})
    flow.commit(
        "sessions again",
        {
            "db/migration/V9__drop_sessions.sql": "DROP TABLE sessions;\n",
            "db/migration/V10__sessions_again.sql": "CREATE TABLE sessions (id bigint, token text);\n",
        },
    )
    assert "drops-table" in all_codes(promoted(flow))


def test_mysql_alter_table_keeps_the_actions_after_drop_index() -> None:
    # MySQL: one ALTER TABLE, its actions on lines of their own.
    # Today a line that starts with DROP INDEX is taken for the start of a new statement (the
    # rule meant for T-SQL without semicolons), the ALTER TABLE is cut in two, and the second
    # half is read as "Drop index idx_a": the dropped column is nowhere, no signal at all.
    # Should: a line inside an unfinished ALTER TABLE (it ends with a comma) starts no statement.
    operations = sql.describe("ALTER TABLE users\n  DROP INDEX idx_a,\n  DROP COLUMN legacy;\n")
    assert "drops-column" in codes(operations), [operation.summary for operation in operations]


def test_a_mysql_string_in_double_quotes_does_not_swallow_what_follows() -> None:
    # MySQL writes strings in double quotes too, with \" inside them.
    # Today the second reading (backslash escapes) is only made for single quotes: "6\" nails"
    # ends at the escaped quote, the next quote opens a string that runs to the end of the file,
    # and the DROP TABLE after it is never seen.
    # Should: the backslash reading covers double quotes as well.
    operations = sql.describe('UPDATE items SET name = "6\\" nails" WHERE id = 1;\nDROP TABLE legacy;\n')
    assert "drops-table" in codes(operations), [operation.summary for operation in operations]


def test_a_tsql_drop_behind_an_if_on_one_line_is_seen() -> None:
    # The usual guard in SQL Server scripts, written on one line.
    # Today the statement starts with IF, matches nothing, and is listed as plain "SQL".
    # Should: the DROP TABLE is found (attention), as it is when it stands on a line of its own.
    operations = sql.describe("IF OBJECT_ID('dbo.Users', 'U') IS NOT NULL DROP TABLE dbo.Users;\n")
    assert "drops-table" in codes(operations), [operation.summary for operation in operations]


def test_a_tsql_delete_without_from_is_a_delete() -> None:
    # T-SQL allows DELETE without FROM.
    # Today `DELETE dbo.Users` is listed as plain "SQL"; after a SET line without a semicolon the
    # whole statement disappears from the report (SET is one of the quiet keywords).
    # Should: "deletes-all" at attention, as for DELETE FROM dbo.Users.
    assert "deletes-all" in codes(sql.describe("DELETE dbo.Users;\n"))
    assert "deletes-all" in codes(sql.describe("SET XACT_ABORT ON\nDELETE dbo.Users\n"))


def test_statements_inside_a_procedure_body_are_defined_not_run() -> None:
    # A MySQL (or T-SQL, or BEGIN ATOMIC) body has semicolons of its own.
    # Today the body is split at its first semicolon: what follows is read as statements of the
    # migration, and the TRUNCATE the procedure would run one day is reported as "Deletes every
    # row" at the attention level, while the migration only defines a procedure.
    # Should: between BEGIN and END of a CREATE PROCEDURE / FUNCTION / TRIGGER nothing is run.
    body = "CREATE PROCEDURE cleanup()\nBEGIN\n  DELETE FROM sessions WHERE expired = 1;\n  TRUNCATE TABLE scratch;\nEND;\n"
    operations = sql.describe(body)
    assert "truncates" not in codes(operations), [operation.summary for operation in operations]


def test_a_migration_saved_as_utf16_is_not_passed_over(flow: Sandbox) -> None:
    # SQL Server Management Studio saves scripts as UTF-16. To git that is a binary file.
    # Today read_many leaves out anything with a NUL byte, and the collector skips a migration
    # without text: the file that drops a table is not in the report at all.
    # Should: README, "what could not be read is said, not passed over": decode it, or list the
    # migration with a "could not be read" check.
    flow.commit("work", {"app.py": "1\n"})
    path = flow.path / "db" / "migrations" / "005_drop_users.sql"
    path.parent.mkdir(parents=True)
    path.write_bytes("DROP TABLE users;\r\n".encode("utf-16"))
    flow.commit("drop users")
    assert [migration.path for migration in promoted(flow)] == ["db/migrations/005_drop_users.sql"]


def test_a_migration_too_large_to_read_is_said_to_be_unread(flow: Sandbox) -> None:
    # A data load of a little over two megabytes, with a DROP TABLE at its end.
    # Today a file larger than MAX_BLOB is not read and the collector skips it without a word.
    # Should: the migration is listed, with a check that says it was too large to read.
    load = "INSERT INTO prices (id, amount) VALUES (1, 100);\n" * 45_000 + "DROP TABLE users;\n"
    flow.commit("load", {"db/migrations/006_load.sql": load})
    assert [migration.path for migration in promoted(flow)] == ["db/migrations/006_load.sql"]


# -- Django ----------------------------------------------------------------------------------------------


def migration(operations: str, dependencies: str = "[]", extra: str = "") -> str:
    return (
        "from django.db import migrations, models\n\n\n"
        "class Migration(migrations.Migration):\n"
        f"    dependencies = {dependencies}\n{extra}"
        f"    operations = [\n{operations}    ]\n"
    )


LEGACY_FIELDS = '[("id", models.AutoField(primary_key=True)), ("ref", models.CharField(max_length=5))]'


def test_a_model_that_became_managed_has_a_table_of_djangos(flow: Sandbox) -> None:
    # A legacy table is adopted with managed = False; later the model is made managed, which
    # Django writes as AlterModelOptions. From then on RemoveField and DeleteModel touch the table.
    # Today a model once created unmanaged stays "tableless" for ever: both operations are
    # reported as "(a proxy or unmanaged model: no table of Django's is touched)" with no signal.
    # Should: AlterModelOptions without managed=False (and a later CreateModel of the same name
    # without it) make the model one with a table again.
    unmanaged = (
        f'        migrations.CreateModel(name="Legacy", fields={LEGACY_FIELDS}, options={{"managed": False}}),\n'
    )
    managed = '        migrations.AlterModelOptions(name="legacy", options={}),\n'
    on_production(
        flow,
        {
            "shop/migrations/__init__.py": "",
            "shop/migrations/0001_initial.py": migration(unmanaged),
            "shop/migrations/0002_managed.py": migration(managed, '[("shop", "0001_initial")]'),
        },
    )
    drop = '        migrations.RemoveField(model_name="legacy", name="ref"),\n'
    flow.commit("drop ref", {"shop/migrations/0003_drop.py": migration(drop, '[("shop", "0002_managed")]')})
    assert "drops-column" in all_codes(promoted(flow))


def test_a_table_made_under_the_name_of_a_deleted_proxy_is_a_table() -> None:
    # A proxy model is deleted and, later, a real model takes its name.
    # Today the name stays in AppState.tableless (DeleteModel and CreateModel do not take it out),
    # so deleting the real model is reported as touching no table.
    # Should: "drops-table" at attention.
    history = [
        'migrations.CreateModel(name="Report", fields=[], options={"proxy": True}, bases=("shop.order",))',
        'migrations.DeleteModel(name="Report")',
        'migrations.CreateModel(name="Report", fields=[("id", models.AutoField(primary_key=True))])',
    ]
    state = django.AppState()
    for written in history:
        (call,) = django.parse(migration(f"        {written},\n")).operations  # type: ignore[union-attr]
        state.apply(call)
    (call,) = django.parse(migration('        migrations.DeleteModel(name="Report"),\n')).operations  # type: ignore[union-attr]
    assert codes([django.describe(call, state, set(), frozenset(state.models))]) == ["drops-table"]


def test_operations_added_after_the_list_are_said_to_be_unread() -> None:
    # README: "a list of operations put together at run time" is said, not passed over.
    # Today only `operations = ...` is looked at. `operations += [...]` in the class body, an
    # `if` around an append, or `Migration.operations.append(...)` after the class are not read
    # and not said: the DeleteModel below is in no report, and `unread` is False.
    # Should: the operations are read, or the migration is flagged "unread-operations".
    source = migration(
        '        migrations.AddField(model_name="order", name="note", field=models.TextField(null=True)),\n'
    )
    source += '    operations += [migrations.DeleteModel(name="Order")]\n'
    parsed = django.parse(source)
    assert parsed is not None
    assert parsed.unread or "DeleteModel" in [django._name_of(call) for call in parsed.operations]


def test_a_squash_of_migrations_production_already_ran_raises_no_alarm(flow: Sandbox) -> None:
    # 0001 and 0002 are on production; 0002 dropped a column long ago. The promotion adds a squash
    # of the two (squashmigrations keeps the RemoveField when a RunPython stands between them).
    # The squash itself says: "databases that applied them all skip it".
    # Today the RemoveField inside the squash is reported at the attention level, as if the
    # column were about to be dropped on production.
    # Should: what a squash repeats from migrations that the base already has is not flagged.
    create = f'        migrations.CreateModel(name="Order", fields={LEGACY_FIELDS}),\n'
    drop = '        migrations.RemoveField(model_name="order", name="ref"),\n'
    on_production(
        flow,
        {
            "shop/migrations/__init__.py": "",
            "shop/migrations/0001_initial.py": migration(create),
            "shop/migrations/0002_drop.py": migration(drop, '[("shop", "0001_initial")]'),
        },
    )
    noop = "        migrations.RunPython(migrations.RunPython.noop, migrations.RunPython.noop),\n"
    replaces = '    replaces = [("shop", "0001_initial"), ("shop", "0002_drop")]\n'
    flow.commit(
        "squash", {"shop/migrations/0001_squashed_0002_drop.py": migration(create + noop + drop, "[]", replaces)}
    )
    (squash,) = promoted(flow)
    assert squash.level != "attention", [signal.message for signal in squash.all_signals()]


# -- Alembic ---------------------------------------------------------------------------------------------

REVISION = 'revision = "a1"\ndown_revision = None\nfrom alembic import op\nimport sqlalchemy as sa\n\n\n'


def test_alembic_create_table_if_not_exists_does_not_prove_the_table_is_new() -> None:
    # The SQL reader already knows this: CREATE TABLE IF NOT EXISTS may find the table there,
    # with rows in it. Alembic writes the same as create_table(..., if_not_exists=True).
    # Today the table counts as created by this promotion and the dropped column gets no signal.
    # Should: "drops-column" at attention.
    source = REVISION + (
        "def upgrade():\n"
        '    op.create_table("users", sa.Column("id", sa.Integer), if_not_exists=True)\n'
        '    op.drop_column("users", "legacy")\n'
    )
    parsed = alembic.parse(source, set())
    assert parsed is not None and "drops-column" in codes(parsed.operations)


def test_alembic_create_table_under_a_condition_does_not_prove_the_table_is_new() -> None:
    # "Create it unless it is there" is written with an if as often as with a flag.
    # Today a create_table anywhere in upgrade() makes the table new for everything after it.
    # Should: a table created only under a condition is not known to be new.
    source = REVISION + (
        "def upgrade():\n"
        '    if not sa.inspect(op.get_bind()).has_table("users"):\n'
        '        op.create_table("users", sa.Column("id", sa.Integer))\n'
        '    op.drop_column("users", "legacy")\n'
    )
    parsed = alembic.parse(source, set())
    assert parsed is not None and "drops-column" in codes(parsed.operations)


def test_an_alembic_helper_reached_through_a_module_or_an_object_is_said_to_be_unread() -> None:
    # README: "a helper imported from another module" is said, not passed over.
    # Today only a bare name (`drop_legacy()`) counts as a helper from elsewhere. `helpers.drop(op)`
    # and a method of a class in the same file are followed nowhere and flagged nowhere: the
    # migration is listed as doing nothing, and `unread` is False.
    # Should: the method is read when it is in the file; otherwise `unread` is True.
    through_module = REVISION + (
        "from myproject.db import helpers\n\n\ndef upgrade():\n    helpers.drop_legacy_tables(op)\n"
    )
    parsed = alembic.parse(through_module, set())
    assert parsed is not None and (parsed.unread or parsed.operations)
    through_object = REVISION + (
        'class Cleanup:\n    def run(self):\n        op.drop_table("users")\n\n\ndef upgrade():\n    Cleanup().run()\n'
    )
    parsed = alembic.parse(through_object, set())
    assert parsed is not None and (parsed.unread or "drops-table" in codes(parsed.operations))
