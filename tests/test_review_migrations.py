"""Review findings in the migration readers. Each test failed when it was written and says what should happen."""

from __future__ import annotations

import pytest

from whatships import migrations
from whatships.gitrepo import FileChange
from whatships.migrations import alembic, sql
from whatships.model import Operation

from .conftest import Sandbox
from .test_migrations import INITIAL, add, codes, collect, django_file


@pytest.fixture
def shop(sandbox: Sandbox) -> Sandbox:
    sandbox.commit("start", {"shop/migrations/__init__.py": "", "shop/migrations/0001_initial.py": INITIAL})
    sandbox.branch("stage")
    return sandbox


def signal_codes(operations: list[Operation]) -> list[str]:
    return [signal.code for operation in operations for signal in operation.signals]


# -- SQL -------------------------------------------------------------------------------------------


def test_a_new_table_in_a_schema_does_not_silence_the_rest_of_the_schema() -> None:
    # `public.audit_log` is new; `public.users` is not. Today the new table is remembered as "public",
    # so every later statement on a `public.*` table loses its signals. The drop must stay flagged.
    operations = sql.describe("CREATE TABLE public.audit_log (id int);\nDROP TABLE public.users;", set())
    assert "drops-table" in signal_codes(operations)


def test_create_table_if_not_exists_does_not_prove_the_table_is_new() -> None:
    # IF NOT EXISTS is written because the table may already be there, with rows in it.
    operations = sql.describe("CREATE TABLE IF NOT EXISTS users (id int);\nALTER TABLE users DROP COLUMN email;", set())
    assert "drops-column" in signal_codes(operations)


def test_a_backslash_before_a_closing_quote_does_not_swallow_the_statements_after_it() -> None:
    # Standard SQL and PostgreSQL: '\' is a complete string. Today the DROP and the DELETE are read as
    # part of a string and never reported.
    text = r"""UPDATE t SET a = 1 WHERE b LIKE '%\_%' ESCAPE '\';
DROP TABLE users;
DELETE FROM accounts;"""
    found = signal_codes(sql.describe(text))
    assert "drops-table" in found and "deletes-all" in found


def test_a_do_block_is_not_passed_as_harmless() -> None:
    # The body is not read, which is fine, but then it has to say so (as RunSQL built at run time does).
    operations = sql.describe("DO $$ BEGIN ALTER TABLE users DROP COLUMN email; DROP TABLE legacy; END $$;")
    assert signal_codes(operations), "a PL/pgSQL block that drops a table is listed with no signal at all"


def test_a_delete_inside_a_with_is_seen() -> None:
    operations = sql.describe("WITH gone AS (DELETE FROM users RETURNING *) INSERT INTO archive SELECT * FROM gone;")
    assert signal_codes(operations), "every row of users is deleted and nothing is flagged"


def test_every_table_of_one_drop_statement_is_named() -> None:
    operations = sql.describe("DROP TABLE IF EXISTS tmp_a, users;")
    assert any("users" in operation.summary for operation in operations)


def test_a_repeatable_flyway_migration_is_meant_to_be_edited() -> None:
    # R__*.sql is run again whenever it changes: that is what it is for. Not "edited after it was applied".
    change = FileChange("M", "db/migration/R__views.sql")
    migration = migrations._sql_file(change, "CREATE OR REPLACE VIEW v AS SELECT 1;\n", set())
    assert "edited-applied-migration" not in codes(migration)


# -- Django ----------------------------------------------------------------------------------------


def test_a_squash_in_the_same_promotion_does_not_hide_a_dropped_column(shop: Sandbox) -> None:
    # The squash "creates" Order again, so Order counts as created by this promotion and the
    # RemoveField in the next new migration loses its signal. The table is as old as production.
    squash = django_file(
        INITIAL.split("operations = [\n", 1)[1].rsplit("\n    ]", 1)[0],
        "[]",
        '    replaces = [("shop", "0001_initial")]\n',
    )
    shop.commit("squash", {"shop/migrations/0001_squashed_0001_initial.py": squash})
    add(shop, "0002_drop", '        migrations.RemoveField(model_name="order", name="note"),')
    dropped = next(m for m in collect(shop) if m.name == "0002_drop")
    assert "drops-column" in codes(dropped)


def test_operations_that_are_not_one_literal_list_are_said_to_be_unread(shop: Sandbox) -> None:
    # `operations = COMMON + [...]` (or a starred list, or a helper call) is read as "no operations".
    # A DeleteModel is in there. The report must at least say it could not read the list.
    text = (
        "from django.db import migrations\n\nCOMMON = []\n\n\nclass Migration(migrations.Migration):\n"
        '    dependencies = [("shop", "0001_initial")]\n'
        '    operations = COMMON + [\n        migrations.DeleteModel(name="Order"),\n    ]\n'
    )
    shop.commit("drop", {"shop/migrations/0002_drop.py": text})
    (migration,) = collect(shop)
    assert migration.level != "info", "a migration that deletes a model is shown with nothing to say"


def test_an_app_whose_label_is_not_its_directory_is_not_in_conflict(sandbox: Sandbox) -> None:
    # The directory is `shop`, the app label is `store` (AppConfig.label). The dependency on
    # ("store", "0001_initial") is inside the app; today it is not recognised, both migrations count as
    # ends, and every new migration is reported as a conflict `migrate` would refuse.
    sandbox.commit("start", {"shop/migrations/__init__.py": "", "shop/migrations/0001_initial.py": INITIAL})
    sandbox.branch("stage")
    second = django_file(
        '        migrations.AddField(model_name="order", name="x", field=models.TextField(null=True)),',
        '[("store", "0001_initial")]',
    )
    sandbox.commit("second", {"shop/migrations/0002_x.py": second})
    (migration,) = collect(sandbox)
    assert "conflicting-migrations" not in codes(migration)


@pytest.mark.parametrize(
    "field",
    [
        'taggit.managers.TaggableManager(through="taggit.TaggedItem", to="taggit.Tag")',  # no column at all
        'modelcluster.fields.ParentalManyToManyField(blank=True, to="shop.tag")',  # a join table
        'models.GeneratedField(db_persist=True, expression=models.F("id") * 2, output_field=models.IntegerField())',
    ],
)
def test_fields_without_a_plain_column_are_not_not_null_without_default(shop: Sandbox, field: str) -> None:
    add(shop, "0002_field", f'        migrations.AddField(model_name="order", name="extra", field={field}),')
    (migration,) = collect(shop)
    assert "not-null-no-default" not in codes(migration)


def test_deleting_a_proxy_model_drops_no_table(sandbox: Sandbox) -> None:
    proxy = django_file(
        '        migrations.CreateModel(name="VipOrder", fields=[], options={"proxy": True}, bases=("shop.order",)),',
        '[("shop", "0001_initial")]',
    )
    sandbox.commit(
        "start",
        {
            "shop/migrations/__init__.py": "",
            "shop/migrations/0001_initial.py": INITIAL,
            "shop/migrations/0002_proxy.py": proxy,
        },
    )
    sandbox.branch("stage")
    gone = django_file('        migrations.DeleteModel(name="VipOrder"),', '[("shop", "0002_proxy")]')
    sandbox.commit("gone", {"shop/migrations/0003_gone.py": gone})
    (migration,) = collect(sandbox)
    assert "drops-table" not in codes(migration)


def test_moving_an_app_to_another_directory_does_not_rename_its_migrations(shop: Sandbox) -> None:
    # shop/ -> apps/shop/: the app label and the migration names are the same, Django runs nothing again.
    (shop.path / "apps").mkdir()
    shop.git("mv", "shop", "apps/shop")
    shop.commit("move the app")
    for migration in collect(shop):
        assert "renamed-migration" not in codes(migration), migration.path


def test_a_migration_that_cannot_be_parsed_is_still_listed(shop: Sandbox) -> None:
    # A new file in shop/migrations/ that this Python cannot parse (newer syntax, or broken) is left
    # out of the report altogether today. It should be listed as unread.
    shop.commit("broken", {"shop/migrations/0002_drop.py": INITIAL + "\ndef broken(:\n    pass\n"})
    assert [m.name for m in collect(shop)] == ["0002_drop"]


# -- Alembic ---------------------------------------------------------------------------------------

REVISION = 'revision = "b2"\ndown_revision = "a1"\n'


@pytest.mark.parametrize(
    "body",
    [
        "from alembic import op as alembic_op\n\ndef upgrade():\n    alembic_op.drop_table('users')\n",
        "from alembic import op\n\ndef _drop():\n    op.drop_table('users')\n\ndef upgrade():\n    _drop()\n",
        "from alembic import op\nimport sqlalchemy as sa\n\ndef upgrade():\n    op.get_bind().execute(sa.text('DROP TABLE users'))\n",
        # the "multidb" template that ships with Alembic
        "from alembic import op\n\ndef upgrade(engine_name):\n    globals()['upgrade_%s' % engine_name]()\n\n"
        "def upgrade_engine1():\n    op.drop_table('users')\n",
    ],
)
def test_a_dropped_table_is_not_lost_behind_an_alias_or_a_helper(body: str) -> None:
    # Each of these drops `users`. Today: no operations, no signal. Either follow it, or say that
    # upgrade() does something that was not read.
    parsed = alembic.parse(REVISION + body)
    assert parsed is not None and signal_codes(parsed.operations)


def test_a_table_created_in_another_schema_is_another_table() -> None:
    body = (
        "from alembic import op\nimport sqlalchemy as sa\n\ndef upgrade():\n"
        "    op.create_table('users', sa.Column('id', sa.Integer), schema='archive')\n"
        "    op.drop_table('users')\n"
    )
    parsed = alembic.parse(REVISION + body)
    assert parsed is not None and "drops-table" in signal_codes(parsed.operations)


# -- Rails and JavaScript --------------------------------------------------------------------------


def test_rails_change_table_remove_is_a_dropped_column() -> None:
    text = "class X < ActiveRecord::Migration[7.1]\n  def change\n    change_table :users do |t|\n      t.remove :email\n    end\n    remove_reference :orders, :customer\n  end\nend\n"
    migration = migrations._script(FileChange("A", "db/migrate/20240101000000_x.rb"), text, "rails")
    assert "drops-column" in codes(migration)


def test_down_written_before_up_does_not_hide_up() -> None:
    text = "exports.down = (knex) => knex.schema.createTable('users', () => {});\nexports.up = (knex) => knex.schema.dropTable('users');\n"
    migration = migrations._script(FileChange("A", "migrations/20240101_a.js"), text, "script")
    assert "drops-table" in codes(migration)
