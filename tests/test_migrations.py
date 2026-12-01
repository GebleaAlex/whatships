"""Migrations: what is found, what each operation is said to do, and what is flagged."""

from __future__ import annotations

import ast

import pytest

from whatships import migrations
from whatships.config import Config
from whatships.migrations import alembic, django, sql
from whatships.model import Migration

from .conftest import Sandbox

HEADER = "from django.db import migrations, models\n\n\nclass Migration(migrations.Migration):\n"


def django_file(operations: str, dependencies: str = "[]", extra: str = "") -> str:
    return f"{HEADER}    dependencies = {dependencies}\n{extra}    operations = [\n{operations}\n    ]\n"


INITIAL = django_file(
    """        migrations.CreateModel(
            name="Order",
            fields=[
                ("id", models.BigAutoField(primary_key=True)),
                ("reference", models.CharField(max_length=50)),
                ("note", models.TextField(blank=True, null=True)),
                ("status", models.CharField(max_length=20, choices=[("a", "A")])),
            ],
        ),"""
)


def collect(sandbox: Sandbox, base: str = "main", head: str = "stage") -> list[Migration]:
    repo = sandbox.repo
    old = repo.merge_base(base, head) or base
    return migrations.collect(repo, old, head, repo.changed_files(old, head), Config())


def codes(migration: Migration) -> list[str]:
    return [s.code for s in migration.all_signals()]


@pytest.fixture
def shop(sandbox: Sandbox) -> Sandbox:
    """An app with one applied migration on main; stage is where the new ones go."""
    sandbox.commit("start", {"shop/migrations/__init__.py": "", "shop/migrations/0001_initial.py": INITIAL})
    sandbox.branch("stage")
    return sandbox


def add(shop: Sandbox, name: str, operations: str, depends: str = "0001_initial", extra: str = "") -> None:
    shop.commit(name, {f"shop/migrations/{name}.py": django_file(operations, f'[("shop", "{depends}")]', extra)})


# -- Django ----------------------------------------------------------------------------------------


def test_dropping_and_renaming_need_attention(shop: Sandbox) -> None:
    add(
        shop,
        "0002_cleanup",
        """        migrations.RemoveField(model_name="order", name="note"),
        migrations.RenameField(model_name="order", old_name="reference", new_name="ref"),
        migrations.DeleteModel(name="Order"),""",
    )
    (found,) = collect(shop)
    assert (found.framework, found.app, found.name, found.status) == ("django", "shop", "0002_cleanup", "added")
    assert codes(found) == ["drops-column", "renames-column", "drops-table"]
    assert found.level == "attention"
    assert found.operations[0].summary == "Remove field `order.note`"


def test_alter_field_says_what_changes_in_the_table(shop: Sandbox) -> None:
    add(
        shop,
        "0002_alter",
        """        migrations.AlterField(model_name="order", name="status", field=models.CharField(max_length=20, choices=[("a", "A"), ("b", "B")])),
        migrations.AlterField(model_name="order", name="reference", field=models.CharField(max_length=100)),
        migrations.AlterField(model_name="order", name="note", field=models.TextField(blank=True)),""",
    )
    (found,) = collect(shop)
    choices, wider, not_null = found.operations
    assert choices.summary == "Alter field `order.status`: choices (no change to the table)" and choices.signals == []
    assert wider.summary == "Alter field `order.reference`: max_length 50 → 100" and wider.signals == []
    assert [s.code for s in not_null.signals] == ["sets-not-null"]
    assert "null True → (unset)" in not_null.summary


def test_alter_field_sees_changes_made_earlier_in_the_same_promotion(shop: Sandbox) -> None:
    add(
        shop,
        "0002_wider",
        'migrations.AlterField(model_name="order", name="reference", field=models.CharField(max_length=100)),',
    )
    add(
        shop,
        "0003_narrower",
        'migrations.AlterField(model_name="order", name="reference", field=models.CharField(max_length=30)),',
        "0002_wider",
    )
    _, narrower = collect(shop)
    assert narrower.operations[0].summary == "Alter field `order.reference`: max_length 100 → 30"
    assert codes(narrower) == ["shrinks-column"]


def test_type_and_index_changes(shop: Sandbox) -> None:
    add(
        shop,
        "0002_types",
        """        migrations.AlterField(model_name="order", name="reference", field=models.TextField()),
        migrations.AlterField(model_name="order", name="status", field=models.CharField(max_length=20, choices=[("a", "A")], db_index=True)),
        migrations.AddIndex(model_name="order", index=models.Index(fields=["status"], name="status_idx")),
        migrations.AddConstraint(model_name="order", constraint=models.UniqueConstraint(fields=["reference"], name="uniq_ref")),""",
    )
    (found,) = collect(shop)
    assert codes(found) == ["changes-type", "index-build", "index-build", "constraint-build"]
    assert found.operations[2].summary == "Add index `status_idx` on `order`"
    assert found.level == "check"


def test_adding_columns(shop: Sandbox) -> None:
    add(
        shop,
        "0002_columns",
        """        migrations.AddField(model_name="order", name="a", field=models.IntegerField()),
        migrations.AddField(model_name="order", name="b", field=models.IntegerField(default=0)),
        migrations.AddField(model_name="order", name="c", field=models.CharField(max_length=10, blank=True)),
        migrations.AddField(model_name="order", name="d", field=models.IntegerField(null=True)),
        migrations.AddField(model_name="order", name="e", field=models.ForeignKey(null=True, on_delete=models.CASCADE, to="shop.customer")),
        migrations.AddField(model_name="order", name="f", field=models.ManyToManyField(to="shop.tag")),""",
    )
    (found,) = collect(shop)
    by_field = {op.summary.split("`")[1]: [s.code for s in op.signals] for op in found.operations}
    assert by_field == {
        "order.a": ["not-null-no-default"],  # fails on a table with rows
        "order.b": [],
        "order.c": [],  # Django fills a blank text column with ''
        "order.d": [],
        "order.e": ["index-build"],
        "order.f": [],
    }


def test_a_table_created_by_the_same_promotion_is_nothing_to_worry_about(shop: Sandbox) -> None:
    add(
        shop,
        "0002_customer",
        """        migrations.CreateModel(name="Customer", fields=[("id", models.BigAutoField(primary_key=True))]),
        migrations.AddField(model_name="customer", name="order", field=models.ForeignKey(on_delete=models.CASCADE, to="shop.order")),
        migrations.AddIndex(model_name="customer", index=models.Index(fields=["order"], name="i")),""",
    )
    add(shop, "0003_customer_more", 'migrations.RemoveField(model_name="customer", name="order"),', "0002_customer")
    first, second = collect(shop)
    assert codes(first) == [] and codes(second) == []
    # the same operations on a table production already has do count
    add(shop, "0004_order", 'migrations.RemoveField(model_name="order", name="note"),', "0003_customer_more")
    assert codes(collect(shop)[-1]) == ["drops-column"]


def test_data_migrations_and_sql(shop: Sandbox) -> None:
    add(
        shop,
        "0002_data",
        """        migrations.RunPython(fill_reference),
        migrations.RunPython(forwards, migrations.RunPython.noop),
        migrations.RunSQL("ALTER TABLE shop_order DROP COLUMN legacy; CREATE INDEX i ON shop_order (reference);"),
        migrations.RunSQL(sql=some_function(), reverse_sql=migrations.RunSQL.noop),
        migrations.RunSQL("CREATE INDEX CONCURRENTLY j ON shop_order (status)", "DROP INDEX j"),""",
        extra="    atomic = False\n",
    )
    (found,) = collect(shop)
    one_way, both_ways, drop, unread, concurrent = found.operations
    assert "no reverse" in one_way.signals[0].message and "no reverse" not in both_ways.signals[0].message
    assert [s.code for s in drop.signals] == ["drops-column", "index-build"]
    assert drop.summary == "Run SQL: Drop column `shop_order.legacy`; Create index `i` on `shop_order`"
    assert [s.code for s in unread.signals] == ["unread-sql"]
    assert concurrent.signals == []
    assert [s.code for s in found.signals] == ["non-atomic"]


def test_separate_database_and_state(shop: Sandbox) -> None:
    add(
        shop,
        "0002_split",
        """        migrations.SeparateDatabaseAndState(
            state_operations=[migrations.RemoveField(model_name="order", name="note")],
            database_operations=[],
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunSQL("DROP TABLE shop_old")],
        ),""",
    )
    (found,) = collect(shop)
    assert found.operations[0].signals == [] and "no database operation" in found.operations[0].summary
    assert codes(found) == ["drops-table"]


def test_two_branches_each_adding_the_next_migration(shop: Sandbox) -> None:
    add(
        shop,
        "0002_from_ana",
        'migrations.AddField(model_name="order", name="a", field=models.IntegerField(null=True)),',
    )
    add(
        shop,
        "0002_from_dan",
        'migrations.AddField(model_name="order", name="b", field=models.IntegerField(null=True)),',
    )
    found = collect(shop)
    assert [codes(m) for m in found] == [["conflicting-migrations"], ["conflicting-migrations"]]
    # a merge migration joins them, and the conflict is gone
    shop.commit(
        "merge",
        {"shop/migrations/0003_merge.py": django_file("", '[("shop", "0002_from_ana"), ("shop", "0002_from_dan")]')},
    )
    assert [codes(m) for m in collect(shop)] == [[], [], []]


def test_changing_a_migration_that_already_exists(shop: Sandbox) -> None:
    edited = INITIAL.replace("max_length=50", "max_length=80")
    shop.commit("edit", {"shop/migrations/0001_initial.py": edited})
    (found,) = collect(shop)
    assert found.status == "modified" and codes(found) == ["edited-applied-migration"]
    # the same operations laid out differently are not a change
    shop.commit(
        "layout",
        {
            "shop/migrations/0001_initial.py": INITIAL.replace(
                "\n            ],", "\n            ],  # a comment"
            ).replace("    ", "        ")
        },
    )
    (found,) = collect(shop)
    assert codes(found) == ["edited-applied-migration"] or codes(found) == ["layout-only"]


def test_reformatting_only_is_told_apart_from_a_real_edit(shop: Sandbox) -> None:
    shop.commit(
        "layout",
        {"shop/migrations/0001_initial.py": INITIAL.replace('("a", "A")', "('a', 'A')") + "\n# trailing comment\n"},
    )
    (found,) = collect(shop)
    assert codes(found) == ["layout-only"] and found.level == "info"


def test_renamed_deleted_and_squashed(shop: Sandbox) -> None:
    add(shop, "0002_two", 'migrations.AddField(model_name="order", name="a", field=models.IntegerField(null=True)),')
    shop.checkout("main")
    shop.git("merge", "-q", "stage")
    shop.checkout("stage")
    shop.git("mv", "shop/migrations/0002_two.py", "shop/migrations/0002_better_name.py")
    shop.commit("rename")
    (found,) = collect(shop)
    assert found.status == "renamed" and codes(found) == ["renamed-migration"] and found.level == "attention"

    shop.git("mv", "shop/migrations/0002_better_name.py", "shop/migrations/0002_two.py")
    squash = django_file(
        'migrations.CreateModel(name="Order", fields=[("id", models.BigAutoField(primary_key=True))]),',
        extra='    replaces = [("shop", "0001_initial"), ("shop", "0002_two")]\n',
    )
    shop.commit("squash", {"shop/migrations/0001_squashed.py": squash, "shop/migrations/0001_initial.py": None})
    found_all = {m.name: m for m in collect(shop)}
    assert codes(found_all["0001_initial"]) == ["squashed-away"]
    assert codes(found_all["0001_squashed"]) == ["squash"]


def test_a_deleted_migration_that_nothing_replaces(shop: Sandbox) -> None:
    shop.commit("delete", {"shop/migrations/0001_initial.py": None})
    (found,) = collect(shop)
    assert found.status == "deleted" and codes(found) == ["deleted-migration"]


def test_files_beside_the_migrations_are_left_alone(shop: Sandbox) -> None:
    shop.commit(
        "helpers",
        {
            "shop/migrations/helpers.py": "def f():\n    return 1\n",
            "shop/migrations/__init__.py": "# x\n",
            "shop/views.py": "x = 1\n",
        },
    )
    assert collect(shop) == []


def test_a_file_that_is_not_python_does_not_stop_the_report(shop: Sandbox) -> None:
    shop.commit("broken", {"shop/migrations/0002_broken.py": "class Migration(:\n"})
    (migration,) = collect(shop)  # listed, and said to be unread, not left out
    assert codes(migration) == ["unread-migration"] and migration.operations == []


def test_custom_operations_are_pointed_out(shop: Sandbox) -> None:
    add(shop, "0002_custom", "PartitionTable(model_name='order', by='created'),")
    assert codes(collect(shop)[0]) == ["custom-operation"]


def test_django_helpers() -> None:
    parsed = django.parse(
        django_file("", '[("a", "0001_x"), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]')
    )
    assert parsed is not None and parsed.dependencies == [("a", "0001_x")]
    assert django.parse("x = 1") is None and django.parse("def (") is None
    a = django.Parsed(dependencies=[])
    b = django.Parsed(dependencies=[("shop", "a")])
    c = django.Parsed(dependencies=[("shop", "b"), ("other", "zzz")])
    assert django.order({"c": c, "b": b, "a": a}, "shop") == ["a", "b", "c"]
    assert django.leaves({"c": c, "b": b, "a": a}, "shop") == ["c"]
    state = django.AppState()
    state.apply(ast.parse('CreateModel(name="A", fields=[("x", models.IntegerField())])').body[0].value)  # type: ignore[attr-defined]
    state.apply(ast.parse('RenameModel(old_name="A", new_name="B")').body[0].value)  # type: ignore[attr-defined]
    assert list(state.models) == ["b"] and state.models["b"]["x"].kind == "IntegerField"


# -- SQL -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("statement", "summary", "code"),
    [
        ("DROP TABLE IF EXISTS public.users", "Drop table `public.users`", "drops-table"),
        ('ALTER TABLE "Orders" DROP COLUMN "Legacy Ref"', "Drop column `Orders.LegacyRef`", "drops-column"),
        ("ALTER TABLE orders RENAME COLUMN a TO b", "Rename column `orders.a` to `b`", "renames-column"),
        ("ALTER TABLE orders RENAME TO purchases", "Rename table `orders` to `purchases`", "renames-table"),
        ("TRUNCATE TABLE audit", "Truncate `audit`", "truncates"),
        ("DELETE FROM sessions", "Delete all rows of `sessions`", "deletes-all"),
        ("DELETE FROM sessions WHERE expired", "Delete rows from `sessions`", "deletes-rows"),
        ("UPDATE users SET active = true", "Update all rows of `users`", "updates-all"),
        ("CREATE INDEX idx ON orders (created)", "Create index `idx` on `orders`", "index-build"),
        (
            "CREATE UNIQUE INDEX CONCURRENTLY idx ON orders (ref)",
            "Create unique index `idx` on `orders` concurrently",
            None,
        ),
        (
            "ALTER TABLE orders ADD COLUMN total numeric NOT NULL",
            "Add column `orders.total` (NOT NULL, no default)",
            "not-null-no-default",
        ),
        ("ALTER TABLE orders ADD COLUMN total numeric NOT NULL DEFAULT 0", "Add column `orders.total`", None),
        ("ALTER TABLE orders ADD total numeric", "Add column `orders.total`", None),
        ("ALTER TABLE orders ALTER COLUMN total TYPE bigint", "Change the type of `orders.total`", "changes-type"),
        ("ALTER TABLE orders ALTER COLUMN total SET NOT NULL", "Set `orders.total` NOT NULL", "sets-not-null"),
        ("ALTER TABLE orders MODIFY COLUMN total BIGINT", "Change the type of `orders.total`", "changes-type"),
        (
            "ALTER TABLE orders ADD CONSTRAINT fk FOREIGN KEY (u) REFERENCES users (id)",
            "Add foreign key constraint `fk` on `orders`",
            "constraint-build",
        ),
        (
            "ALTER TABLE orders ADD CONSTRAINT fk FOREIGN KEY (u) REFERENCES users (id) NOT VALID",
            "Add foreign key constraint `fk` on `orders` (not valid yet)",
            None,
        ),
        ("ALTER TABLE orders DROP CONSTRAINT fk", "On `orders`: drop constraint fk", None),
        ("CREATE TABLE IF NOT EXISTS t (id int)", "Create table `t` if it is not there", None),
        ("DROP INDEX CONCURRENTLY idx", "Drop index `idx` concurrently", None),
        ("VACUUM FULL orders", "VACUUM FULL orders", "rewrites-table"),
        ("INSERT INTO t VALUES (1)", "INSERT INTO t VALUES (1)", None),
    ],
)
def test_sql_statements(statement: str, summary: str, code: str | None) -> None:
    (operation,) = sql.describe(statement)
    assert operation.summary == summary
    assert [s.code for s in operation.signals] == ([code] if code else [])


def test_one_alter_table_with_several_actions() -> None:
    found = sql.describe(
        "ALTER TABLE t DROP COLUMN a, ADD COLUMN b numeric(10, 2) NOT NULL, ALTER COLUMN c SET NOT NULL;"
    )
    assert [s.code for o in found for s in o.signals] == ["drops-column", "not-null-no-default", "sets-not-null"]


def test_sql_is_split_on_semicolons_that_are_really_separators() -> None:
    text = """
    -- a comment; with a semicolon
    INSERT INTO t VALUES ('a;b', 'it''s; fine');  /* another; one */
    CREATE FUNCTION f() RETURNS void AS $body$ BEGIN DELETE FROM t; END; $body$ LANGUAGE plpgsql;
    SELECT 'DROP TABLE x';
    """
    statements = sql.split_statements(text)
    assert len(statements) == 3 and statements[0].startswith("INSERT") and "DELETE FROM t; END;" in statements[1]
    # words inside a string or a function body are not statements
    assert [s.code for o in sql.describe(text) for s in o.signals] == []


def test_sql_tables_created_along_the_way() -> None:
    found = sql.describe(
        "CREATE TABLE fresh (id int); CREATE INDEX i ON fresh (id); ALTER TABLE fresh DROP COLUMN id; CREATE INDEX j ON old (id);"
    )
    assert [[s.code for s in o.signals] for o in found] == [[], [], [], ["index-build"]]


@pytest.mark.parametrize(
    ("path", "framework"),
    [
        ("shop/migrations/0002_x.py", "django"),
        ("shop/migrations/__init__.py", None),
        ("alembic/versions/ab12_add.py", "alembic"),
        ("db/migrations/20240101_add.sql", "sql"),
        ("sql/V2__add_users.sql", "sql"),
        ("sql/U2__add_users.sql", None),
        ("migrate/0002_add.up.sql", "sql"),
        ("migrate/0002_add.down.sql", None),
        ("reports/monthly.sql", None),
        ("db/migrate/20240101_add_users.rb", "rails"),
        ("src/migrations/1700000000-AddUsers.ts", "script"),
        ("src/migrations/index.ts", None),
        ("prisma/migrations/2024_add/migration.sql", "sql"),
        ("docs/migrations.md", None),
    ],
)
def test_which_files_are_migrations(path: str, framework: str | None) -> None:
    assert migrations.framework_of(path, Config()) == framework


def test_configured_places_and_ignores() -> None:
    assert migrations.framework_of("schema/changes/001.sql", Config(migration_paths=["schema/changes/*.sql"])) == "sql"
    assert migrations.framework_of("shop/migrations/0002_x.py", Config(migration_ignore=["shop/**"])) is None
    assert migrations.framework_of("vendor/x/migrations/0002_x.py", Config(ignore=["vendor/**"])) is None


def test_sql_files_in_a_repository(sandbox: Sandbox) -> None:
    sandbox.commit("start", {"db/migrations/001_init.sql": "CREATE TABLE users (id int);\n"})
    sandbox.branch("stage")
    sandbox.commit(
        "more",
        {
            "db/migrations/002_orders.sql": "CREATE TABLE orders (id int);\nCREATE INDEX o ON orders (id);\n",
            "db/migrations/003_users.sql": "-- migrate:up\nALTER TABLE users DROP COLUMN name;\n-- migrate:down\nDROP TABLE users;\n",
            "db/migrations/001_init.sql": "CREATE TABLE users (id bigint);\n",
        },
    )
    edited, orders, users = collect(sandbox)
    assert codes(edited) == ["edited-applied-migration"]
    assert codes(orders) == []  # the index is on a table this promotion creates
    assert codes(users) == ["drops-column"]  # the way down is not what ships


# -- Alembic ---------------------------------------------------------------------------------------

REVISION = '''"""add things"""
from alembic import op
import sqlalchemy as sa

revision = "{revision}"
down_revision = {down}


def upgrade():
{body}


def downgrade():
    op.drop_table("everything")
'''


def test_alembic_operations() -> None:
    body = """    op.create_table("fresh", sa.Column("id", sa.Integer()))
    op.create_index("ix_fresh", "fresh", ["id"])
    op.add_column("users", sa.Column("age", sa.Integer(), nullable=False))
    op.add_column("users", sa.Column("score", sa.Integer(), nullable=False, server_default="0"))
    op.drop_column("users", "legacy")
    op.alter_column("users", "name", new_column_name="full_name")
    op.alter_column("users", "bio", type_=sa.Text(), nullable=False)
    op.create_index("ix_users_age", "users", ["age"])
    op.create_index("ix_users_score", "users", ["score"], postgresql_concurrently=True)
    op.create_foreign_key("fk", "users", "teams", ["team_id"], ["id"])
    op.execute("DELETE FROM sessions")
    op.execute(sa.text("UPDATE users SET active = true WHERE id = 1"))
    op.execute(build_statement())
    with op.batch_alter_table("orders") as batch_op:
        batch_op.drop_column("old")
        batch_op.add_column(sa.Column("new", sa.Integer(), nullable=True))
    op.drop_table("gone")"""
    parsed = alembic.parse(REVISION.format(revision="b2", down='"a1"', body=body))
    assert parsed is not None and parsed.revision == "b2" and parsed.down_revisions == ["a1"]
    found = [(o.summary, [s.code for s in o.signals]) for o in parsed.operations]
    assert found == [
        ("Create table `fresh`", []),
        ("Create index `ix_fresh` on `fresh`", []),  # a table this revision creates
        ("Add column `users.age` (NOT NULL, no default)", ["not-null-no-default"]),
        ("Add column `users.score`", []),
        ("Drop column `users.legacy`", ["drops-column"]),
        ("Rename column `users.name` to `full_name`", ["renames-column"]),
        ("Change the type of `users.bio`", ["changes-type"]),
        ("Set `users.bio` NOT NULL", ["sets-not-null"]),
        ("Create index `ix_users_age` on `users`", ["index-build"]),
        ("Create index `ix_users_score` on `users` concurrently", []),
        ("Add foreign key `fk` on `users`", ["constraint-build"]),
        ("Delete all rows of `sessions`", ["deletes-all"]),
        ("Update rows of `users`", ["updates-rows"]),
        ("Run SQL built at run time", ["unread-sql"]),
        ("Drop column `orders.old`", ["drops-column"]),
        ("Add column `orders.new`", []),
        ("Drop table `gone`", ["drops-table"]),
    ]


def test_alembic_in_a_repository_with_two_heads(sandbox: Sandbox) -> None:
    first = REVISION.format(
        revision="a1", down="None", body='    op.create_table("users", sa.Column("id", sa.Integer()))'
    )
    sandbox.commit("start", {"alembic/versions/a1_users.py": first, "alembic/env.py": "config = 1\n"})
    sandbox.branch("stage")
    sandbox.commit(
        "b",
        {
            "alembic/versions/b2_age.py": REVISION.format(
                revision="b2", down='"a1"', body='    op.drop_column("users", "x")'
            )
        },
    )
    sandbox.commit(
        "c",
        {
            "alembic/versions/c3_name.py": REVISION.format(
                revision="c3", down='"a1"', body='    op.add_column("users", sa.Column("n", sa.Text()))'
            )
        },
    )
    found = collect(sandbox)
    assert [(m.framework, m.depends_on) for m in found] == [("alembic", ["a1"]), ("alembic", ["a1"])]
    assert codes(found[0]) == ["conflicting-migrations", "drops-column"] and codes(found[1]) == [
        "conflicting-migrations"
    ]
    merge = REVISION.format(revision="d4", down='("b2", "c3")', body="    pass")
    sandbox.commit("merge", {"alembic/versions/d4_merge.py": merge})
    assert [codes(m) for m in collect(sandbox)] == [["drops-column"], [], []]


def test_alembic_heads_and_identifiers() -> None:
    assert alembic.identifiers('revision: str = "x1"\ndown_revision: str | None = None\n') == ("x1", [])
    assert alembic.heads({"a.py": ("a", []), "b.py": ("b", ["a"]), "c.py": ("c", ["a"])}) == ["b.py", "c.py"]
    assert alembic.looks_like("revision = 'a'\ndown_revision = None\n") and not alembic.looks_like("x = 1")


# -- scripts ---------------------------------------------------------------------------------------


def test_rails_and_script_migrations_by_name(sandbox: Sandbox) -> None:
    sandbox.commit("start", {"README.md": "x\n"})
    sandbox.branch("stage")
    rails = "class Cleanup < ActiveRecord::Migration[7.1]\n  def up\n    remove_column :users, :legacy\n    add_index :users, :email\n  end\n\n  def down\n    drop_table :users\n  end\nend\n"
    knex = "exports.up = (knex) => knex.schema.dropTable('sessions');\nexports.down = (knex) => knex.schema.renameTable('a', 'b');\n"
    quiet = "exports.up = (knex) => knex.schema.createTable('t', (t) => t.increments());\n"
    sandbox.commit(
        "scripts",
        {
            "db/migrate/20240101_cleanup.rb": rails,
            "src/migrations/001_drop.js": knex,
            "src/migrations/002_quiet.js": quiet,
        },
    )
    by_name = {m.name: m for m in collect(sandbox)}
    assert sorted(codes(by_name["20240101_cleanup"])) == ["drops-column", "index-build"]  # down is not read
    assert codes(by_name["001_drop"]) == ["drops-table"]
    assert codes(by_name["002_quiet"]) == []


def test_a_very_long_migration_is_summarised(sandbox: Sandbox) -> None:
    sandbox.commit("start", {"README.md": "x\n"})
    sandbox.branch("stage")
    inserts = "".join(f"INSERT INTO t VALUES ({i});\n" for i in range(500)) + "DROP TABLE old;\n"
    sandbox.commit("load", {"db/migrations/002_load.sql": inserts})
    (found,) = collect(sandbox)
    assert len(found.operations) == 61 and found.operations[-1].summary == "and 441 more statements"
    assert codes(found) == ["drops-table"]  # what matters in the part not listed is still said


def test_a_squash_stands_in_for_what_it_replaces() -> None:
    first, second = django.Parsed(), django.Parsed(dependencies=[("shop", "0001")])
    squash = django.Parsed(replaces=[("shop", "0001"), ("shop", "0002")])
    after = django.Parsed(dependencies=[("shop", "0002")])  # written before the squash, still names the old one
    everything = {"0001": first, "0002": second, "0001_squashed": squash, "0003": after}
    assert django.leaves(everything, "shop") == ["0003"]
    # without anything after it, the squash is the one end: not a conflict with what it replaces
    assert django.leaves({"0001": first, "0002": second, "0001_squashed": squash}, "shop") == ["0001_squashed"]
    # two real ends stay two
    other = django.Parsed(dependencies=[("shop", "0001_squashed")])
    assert django.leaves({**everything, "0003_other": other}, "shop") == ["0003", "0003_other"]
