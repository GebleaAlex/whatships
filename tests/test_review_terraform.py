"""Review findings in the Terraform readers. Each test failed when it was written and says what should happen."""

from __future__ import annotations

import contextlib
import json

import pytest

from whatships.config import Config
from whatships.report import Options, build
from whatships.terraform import diff, hcl, plan

from .conftest import Sandbox

DATABASE = 'resource "aws_db_instance" "%s" {\n  engine = "postgres"\n%s}\n'
RESOURCE = 'resource "aws_instance" "a" {\n  %s\n}\n'


def compare(then: str, now: str) -> list:
    return diff.compare({"m/main.tf": then}, {"m/main.tf": now}, "m")


def codes(changes: list) -> list[str]:
    return [signal.code for change in changes for signal in change.signals]


# -- the HCL reader --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("then", "now"),
    [
        ("count = var.n+1", "count = var.n + 1"),  # today: "count changes: instances may be destroyed"
        ('ami = var.x=="a"?"1":"2"', 'ami = var.x == "a" ? "1" : "2"'),
        ("tags = {for k, v in var.m : k=>v}", "tags = { for k, v in var.m : k => v }"),
        ("x = ! var.a", "x = !var.a"),
        ("x = [{a: 1}]", "x = [{ a = 1 }]"),
    ],
)
def test_spacing_around_operators_is_layout(then: str, now: str) -> None:
    # What `terraform fmt` does to a file is not a change.
    assert compare(RESOURCE % then, RESOURCE % now) == []


def test_a_change_inside_a_string_inside_an_interpolation_is_a_change() -> None:
    # Outside the inner quotes the normaliser may tidy; inside them it may not. Today "," and ", "
    # compare equal, and two spaces compare equal to one.
    assert compare(RESOURCE % 'x = "${join(",", var.l)}"', RESOURCE % 'x = "${join(", ", var.l)}"')
    assert compare(RESOURCE % 'x = "${replace(var.a, "  ", "_")}"', RESOURCE % 'x = "${replace(var.a, " ", "_")}"')


def test_deeply_nested_templates_raise_the_readers_own_error() -> None:
    # RecursionError escapes hcl.parse, and diff.compare only catches HclError: the whole report dies.
    with contextlib.suppress(hcl.HclError):
        hcl.parse("x = " + '"${' * 600 + "\n")


def test_a_byte_order_mark_does_not_make_a_file_unreadable() -> None:
    root = hcl.parse("\ufeff" + DATABASE % ("main", ""))
    assert [block.type for block in root.blocks] == ["resource"]


def test_a_heredoc_delimiter_may_hold_a_hyphen() -> None:
    root = hcl.parse("x = <<END-DOC\n}}}\nEND-DOC\ny = 1\n")
    assert set(root.attributes) == {"x", "y"}


def test_a_file_that_cannot_be_read_says_so_loudly() -> None:
    # When a .tf file is beyond the reader, everything in it is out of the report: here a database
    # is removed and the entry is `change file.main.tf` at level info. It has to be at least "check".
    unreadable = "resource {{{ %s\n"
    (change,) = compare(unreadable % (DATABASE % ("main", "")), unreadable % "")
    assert change.level != "info"


# -- comparing two versions ------------------------------------------------------------------------


def test_a_chain_of_moved_blocks_destroys_nothing() -> None:
    now = (
        DATABASE % ("primary", "")
        + "moved {\n  from = aws_db_instance.main\n  to   = aws_db_instance.interim\n}\n"
        + "moved {\n  from = aws_db_instance.interim\n  to   = aws_db_instance.primary\n}\n"
    )
    changes = compare(DATABASE % ("main", ""), now)
    assert [c.action for c in changes] == ["move"], codes(changes)


def test_a_resource_moved_into_a_module_is_not_destroyed() -> None:
    now = 'module "db" {\n  source = "./db"\n}\nmoved {\n  from = aws_db_instance.main\n  to   = module.db.aws_db_instance.main\n}\n'
    assert "destroys-data" not in codes(compare(DATABASE % ("main", ""), now))


def test_a_removed_block_that_destroys_is_a_destroy() -> None:
    # `destroy = true` (also the default) destroys the database. Today: action "forget", level info.
    now = "removed {\n  from = aws_db_instance.main\n  lifecycle {\n    destroy = true\n  }\n}\n"
    (change,) = compare(DATABASE % ("main", ""), now)
    assert change.level == "attention"


def test_a_guard_removed_while_moving_is_still_a_guard_removed() -> None:
    then = DATABASE % ("main", "  lifecycle {\n    prevent_destroy = true\n  }\n")
    now = DATABASE % ("primary", "") + "moved {\n  from = aws_db_instance.main\n  to   = aws_db_instance.primary\n}\n"
    assert "guard-removed" in codes(compare(then, now))


def test_groups_and_rules_beside_a_database_store_nothing() -> None:
    # aws_db_parameter_group, aws_db_subnet_group, a firewall rule: "destroys ... and what it stores" is
    # wrong, and it is at the level that goes to the top of the report.
    then = 'resource "aws_db_parameter_group" "pg" {\n}\nresource "aws_db_subnet_group" "sn" {\n}\nresource "azurerm_mssql_firewall_rule" "fw" {\n}\n'
    assert "destroys-data" not in codes(compare(then, ""))


def test_a_sensitive_variable_and_a_secret_local_are_not_printed() -> None:
    now = (
        'variable "db_password" {\n  sensitive = true\n  default   = "PLANTED-variable"\n}\n'
        'locals {\n  api_token = "PLANTED-local"\n}\n'
        'resource "aws_lambda_function" "f" {\n  secrets = {\n    db = "PLANTED-under-secrets"\n  }\n}\n'
    )
    shown = json.dumps([[a.path, a.before, a.after] for c in compare("", now) for a in c.attributes])
    assert "PLANTED" not in shown


# -- plans -----------------------------------------------------------------------------------------


def test_a_state_file_is_not_a_plan() -> None:
    # `terraform show -json` without a plan file prints the state. Taken for a plan with no changes,
    # it removes every resource change read from the files and the report says nothing happens.
    with pytest.raises(plan.PlanError):
        plan.read(json.dumps({"format_version": "1.0", "terraform_version": "1.9.0", "values": {"root_module": {}}}))


@pytest.mark.parametrize(
    "resource_change",
    [
        {
            "address": "a.b",
            "type": "a",
            "change": {"actions": ["update"], "before": {"x": 1}, "after": {"x": 2}, "after_unknown": True},
        },
        None,
        {"address": "a.b", "type": None, "change": {"actions": ["delete"]}},
    ],
)
def test_a_plan_of_an_odd_shape_is_a_plan_error_or_is_read(resource_change: object) -> None:
    # TypeError and AttributeError reach the user as a traceback today.
    with contextlib.suppress(plan.PlanError):
        plan.read(json.dumps({"format_version": "1.2", "resource_changes": [resource_change]}))


def test_a_plan_for_one_stack_leaves_the_other_stacks_as_the_files_say(flow: Sandbox) -> None:
    # Two stacks. The orders database is removed from stacks/b. A plan is given for stacks/a only,
    # and with it the removal in stacks/b is gone from the report.
    flow.commit("base", {"stacks/a/main.tf": DATABASE % ("main", ""), "stacks/b/main.tf": DATABASE % ("orders", "")})
    for branch in ("stage", "main"):
        flow.checkout(branch)
        flow.git("merge", "-q", "develop")
    flow.checkout("develop")
    flow.commit("drop orders", {"stacks/b/main.tf": "# gone\n"})
    flow.checkout("stage")
    flow.git("merge", "-q", "develop")
    plan_a = json.dumps(
        {
            "format_version": "1.2",
            "resource_changes": [
                {
                    "address": "aws_db_instance.main",
                    "mode": "managed",
                    "type": "aws_db_instance",
                    "change": {"actions": ["no-op"]},
                }
            ],
        }
    )
    report = build(flow.repo, "main", "stage", Config(), Options(plans={"stacks-a.json": plan_a}))
    assert "aws_db_instance.orders" in [change.address for change in report.infrastructure.changes]
