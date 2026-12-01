"""Terraform: reading HCL, comparing two versions of a module, and reading a plan."""

from __future__ import annotations

import json
from dataclasses import asdict

import pytest

from whatships.config import Config
from whatships.model import InfraChange
from whatships.terraform import diff, hcl, plan

from .conftest import Sandbox

# -- HCL -------------------------------------------------------------------------------------------


def test_structure_survives_everything_that_looks_like_a_brace() -> None:
    root = hcl.parse(
        """
# a comment with a brace {
resource "aws_instance" "web" {   // trailing }
  ami  = "ami-${var.release}"
  name = "a-${lookup(var.m, "k", "}")}-z"
  /* a block comment
     with } inside */
  user_data = <<-EOT
    echo "}" > /tmp/x   # not a comment, and not a brace
  EOT
  tags = {
    Name = "web"
    "Env" = var.env,
  }
  ports = [
    80,   # http
    443,
  ]
  lifecycle { prevent_destroy = true }
  dynamic "ingress" {
    for_each = var.rules
    content {
      from_port = ingress.value["port"]
    }
  }
}
variable "x" {}
"""
    )
    web, variable = root.blocks
    assert (web.type, web.labels, variable.labels) == ("resource", ["aws_instance", "web"], ["x"])
    assert web.attributes["ami"] == '"ami-${var.release}"'
    assert web.attributes["name"] == '"a-${lookup(var.m, "k", "}")}-z"'
    assert web.attributes["user_data"].startswith("<<-EOT") and web.attributes["user_data"].endswith("EOT")
    assert web.attributes["ports"] == "[80, 443]"
    assert hcl.explode(web.attributes["tags"]) == {"Name": '"web"', "Env": "var.env"}
    lifecycle, dynamic = web.blocks
    assert lifecycle.attributes == {"prevent_destroy": "true"}
    assert dynamic.labels == ["ingress"] and dynamic.blocks[0].attributes == {"from_port": 'ingress.value["port"]'}


def test_layout_does_not_count() -> None:
    one = hcl.parse('a = merge(local.tags, {\n  Name = "x",\n  Env  = "y",\n})\nb = [1,2,\n3]')
    two = hcl.parse('a = merge(local.tags, { Name = "x", Env = "y" })   # same\nb = [ 1, 2, 3 ]')
    assert one.attributes == two.attributes


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('resource "a" "b" {\n  x = 1\n', "not closed"),
        ("}\n", "closing brace without a block"),
        ('resource "a" "b"\n{\n}', "expected = or {"),
        ("= 3", "unexpected"),
    ],
)
def test_text_that_is_not_hcl_is_refused_with_its_line(text: str, message: str) -> None:
    with pytest.raises(hcl.HclError, match=message):
        hcl.parse(text)


def test_deep_nesting_is_refused_rather_than_overflowing() -> None:
    with pytest.raises(hcl.HclError, match="nested too deeply"):
        hcl.parse("a {" * 5000)


def test_an_object_that_cannot_be_split_stays_whole() -> None:
    assert hcl.explode("{ for k, v in var.m : k => v }") is None
    assert hcl.explode("var.tags") is None
    assert hcl.explode('{ (var.key) = "x" }') is None
    assert hcl.explode("{}") == {}


# -- comparing ---------------------------------------------------------------------------------------

BEFORE = """
terraform {
  required_version = ">= 1.5"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 5.0" }
  }
  backend "s3" {
    bucket = "state"
    key    = "prod"
  }
}
resource "aws_db_instance" "main" {
  instance_class = "db.t3.medium"
  password       = "hunter2"
  lifecycle {
    prevent_destroy = true
  }
  tags = {
    Env = "prod"
  }
}
resource "aws_s3_bucket" "logs" {
  bucket = "logs"
}
resource "aws_sqs_queue" "jobs" {
  name = "jobs"
}
resource "aws_instance" "web" {
  ami   = "ami-1"
  count = 2
}
resource "aws_iam_role" "old" {
  name = "old"
}
variable "region" {
  default = "eu-west-1"
}
output "url" {
  value = aws_instance.web[0].public_dns
}
module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "5.0.0"
}
locals {
  name = "app"
}
"""
AFTER = """
terraform {
  required_version = ">= 1.6"
  required_providers {
    aws = { source = "hashicorp/aws", version = "~> 6.0" }
  }
  backend "s3" {
    bucket = "state-new"
    key    = "prod"
  }
}
resource "aws_db_instance" "main" {
  instance_class = "db.r6g.large"
  password       = "hunter3"
  tags = {
    Env = "production"
  }
}
resource "aws_s3_bucket" "access_logs" {
  bucket = "logs"
}
resource "aws_sqs_queue" "work" {
  name = "jobs"
}
moved {
  from = aws_sqs_queue.jobs
  to   = aws_sqs_queue.work
}
resource "aws_instance" "web" {
  ami   = "ami-2"
  count = 3
}
variable "region" {}
variable "size" {
  type = string
}
module "vpc" {
  source  = "terraform-aws-modules/vpc/aws"
  version = "6.0.0"
}
locals {
  name = "application"
}
"""


def by_address(changes: list[InfraChange]) -> dict[str, InfraChange]:
    return {change.address: change for change in changes}


def codes(change: InfraChange) -> list[str]:
    return [signal.code for signal in change.signals]


def test_what_changed_between_two_versions_of_a_module() -> None:
    found = by_address(diff.compare({"main.tf": BEFORE}, {"main.tf": AFTER}, "infra"))
    assert {address: change.action for address, change in found.items()} == {
        "terraform.backend": "change",
        "terraform": "change",
        "terraform.required_providers.aws": "change",
        "module.vpc": "change",
        "aws_s3_bucket.logs": "remove",
        "aws_iam_role.old": "remove",
        "aws_db_instance.main": "change",
        "aws_instance.web": "change",
        "aws_sqs_queue.work": "move",
        "aws_s3_bucket.access_logs": "add",
        "var.region": "change",
        "var.size": "add",
        "local.name": "change",
        "output.url": "remove",
    }
    assert codes(found["terraform.backend"]) == ["backend-change"] and found["terraform.backend"].level == "attention"
    assert codes(found["module.vpc"]) == ["module-source"]
    assert codes(found["aws_iam_role.old"]) == ["destroys-resource"]
    assert codes(found["aws_instance.web"]) == ["instances-change"]
    assert codes(found["var.region"]) == ["variable-needs-value"] and codes(found["var.size"]) == [
        "variable-needs-value"
    ]
    assert codes(found["output.url"]) == ["output-removed"]
    assert (
        found["aws_sqs_queue.work"].moved_from == "aws_sqs_queue.jobs" and found["aws_sqs_queue.work"].level == "info"
    )


def test_a_rename_nobody_told_terraform_about() -> None:
    found = by_address(diff.compare({"main.tf": BEFORE}, {"main.tf": AFTER}, "infra"))
    gone, new = found["aws_s3_bucket.logs"], found["aws_s3_bucket.access_logs"]
    assert codes(gone) == ["renamed-without-moved"] and gone.level == "attention"
    assert "aws_s3_bucket.access_logs" in gone.signals[0].message and "holds data" in gone.signals[0].message
    assert codes(new) == ["renamed-pair"]


def test_attribute_changes_are_exact_and_secrets_stay_out() -> None:
    database = by_address(diff.compare({"main.tf": BEFORE}, {"main.tf": AFTER}, "infra"))["aws_db_instance.main"]
    changed = {a.path: (a.before, a.after) for a in database.attributes}
    assert changed == {
        "instance_class": ('"db.t3.medium"', '"db.r6g.large"'),
        "password": ("(hidden)", "(hidden)"),
        "tags.Env": ('"prod"', '"production"'),
        "lifecycle.prevent_destroy": ("true", None),
    }
    assert codes(database) == ["guard-removed"] and database.level == "attention"
    assert "hunter" not in json.dumps([asdict(a) for a in database.attributes])


def test_a_stateful_resource_removed_or_changed() -> None:
    before = {
        "db.tf": 'resource "aws_db_instance" "main" {\n  engine = "postgres"\n}\nresource "aws_s3_bucket" "data" {\n  bucket = "d"\n}\n'
    }
    after = {"db.tf": 'resource "aws_db_instance" "main" {\n  engine = "mysql"\n}\n'}
    found = by_address(diff.compare(before, after, "."))
    assert codes(found["aws_s3_bucket.data"]) == ["destroys-data"] and found["aws_s3_bucket.data"].level == "attention"
    assert (
        codes(found["aws_db_instance.main"]) == ["stateful-change"] and found["aws_db_instance.main"].level == "check"
    )


def test_values_in_tfvars_are_never_shown() -> None:
    before = {"prod.tfvars": 'size = "small"\napi_token = "abc"\n'}
    after = {"prod.tfvars": 'size = "big"\napi_token = "abc"\nextra = "top-secret-value"\n'}
    found = diff.compare(before, after, ".")
    assert [(c.address, c.action, c.kind) for c in found] == [
        ("prod.tfvars: size", "change", "tfvar"),
        ("prod.tfvars: extra", "add", "tfvar"),
    ]
    dumped = json.dumps([[asdict(a) for a in c.attributes] for c in found])
    assert "big" not in dumped and "small" not in dumped and "top-secret" not in dumped


def test_the_lock_file_says_which_provider_versions_move() -> None:
    lock = 'provider "registry.terraform.io/hashicorp/aws" {\n  version = "%s"\n  hashes = [\n    "h1:abc",\n  ]\n}\n'
    (change,) = diff.compare({".terraform.lock.hcl": lock % "5.1.0"}, {".terraform.lock.hcl": lock % "5.80.0"}, ".")
    assert (change.address, change.kind, codes(change)) == ("lock.hashicorp/aws", "provider-lock", ["provider-version"])
    assert (change.attributes[0].before, change.attributes[0].after) == ('"5.1.0"', '"5.80.0"')


def test_removed_and_import_blocks() -> None:
    before = {"main.tf": 'resource "aws_s3_bucket" "old" {\n  bucket = "o"\n}\n'}
    after = {
        "main.tf": 'removed {\n  from = aws_s3_bucket.old\n  lifecycle {\n    destroy = false\n  }\n}\nimport {\n  to = aws_s3_bucket.adopted\n  id = "existing"\n}\nresource "aws_s3_bucket" "adopted" {\n  bucket = "existing"\n}\n'
    }
    found = by_address(diff.compare(before, after, "."))
    assert (found["aws_s3_bucket.old"].action, codes(found["aws_s3_bucket.old"])) == ("forget", ["forgotten"])
    assert (found["aws_s3_bucket.adopted"].action, codes(found["aws_s3_bucket.adopted"])) == ("import", ["imported"])


def test_nothing_changed_is_nothing_reported() -> None:
    reformatted = (
        AFTER.replace("  ami   = ", "  ami = ").replace('version = "~> 6.0"', 'version="~> 6.0"') + "\n# a comment\n"
    )
    assert diff.compare({"main.tf": AFTER}, {"other_name.tf": reformatted}, ".") == []


def test_a_file_that_cannot_be_read_is_said_so_not_skipped() -> None:
    (change,) = diff.compare({"main.tf": 'resource "a" "b" {\n'}, {"main.tf": 'resource "a" "b" {\n  x = 1\n'}, ".")
    assert (change.kind, change.action, change.attributes[0].after) == ("unreadable", "change", "(not shown)")


def test_in_a_repository_only_the_directories_asked_for(sandbox: Sandbox) -> None:
    resource = 'resource "aws_sqs_queue" "q" {\n  name = "%s"\n}\n'
    sandbox.commit(
        "start", {"terraform/prod/main.tf": resource % "a", "terraform/stage/main.tf": resource % "a", "app.py": "x\n"}
    )
    sandbox.branch("stage")
    sandbox.commit(
        "change",
        {
            "terraform/prod/main.tf": resource % "b",
            "terraform/stage/main.tf": resource % "c",
            "terraform/prod/.terraform/modules/x/main.tf": resource % "z",
        },
    )
    repo = sandbox.repo
    files = repo.changed_files("main", "stage")

    everything = diff.collect(repo, "main", "stage", files, Config())
    assert [(c.module, c.address, c.file) for c in everything.changes] == [
        ("terraform/prod", "aws_sqs_queue.q", "terraform/prod/main.tf"),
        ("terraform/stage", "aws_sqs_queue.q", "terraform/stage/main.tf"),
    ]
    only_prod = diff.collect(repo, "main", "stage", files, Config(terraform_paths=["terraform/prod"]), lambda path: [7])
    assert [(c.module, c.pull_requests) for c in only_prod.changes] == [("terraform/prod", [7])]
    assert diff.collect(repo, "main", "stage", files, Config(terraform_ignore=["terraform/**"])).changes == []


# -- plans -------------------------------------------------------------------------------------------


def resource_change(
    address: str, actions: list[str], before: object = None, after: object = None, **extra: object
) -> dict[str, object]:
    type_, name = address.rsplit(".", 1)[0].split(".")[-1], address.rsplit(".", 1)[1]
    change = {
        "actions": actions,
        "before": before,
        "after": after,
        **{
            k: v
            for k, v in extra.items()
            if k in ("after_unknown", "before_sensitive", "after_sensitive", "replace_paths", "importing")
        },
    }
    rest = {k: v for k, v in extra.items() if k not in change}
    return {"address": address, "mode": "managed", "type": type_, "name": name, "change": change, **rest}


def test_a_plan_says_what_an_apply_will_do() -> None:
    document = {
        "format_version": "1.2",
        "resource_changes": [
            resource_change("aws_instance.same", ["no-op"], {"ami": "a"}, {"ami": "a"}),
            resource_change(
                "aws_instance.new", ["create"], None, {"ami": "ami-1", "tags": {}}, after_unknown={"id": True}
            ),
            resource_change(
                "aws_instance.web",
                ["update"],
                {"ami": "ami-1", "type": "t3.micro"},
                {"ami": "ami-2", "type": "t3.micro"},
            ),
            resource_change(
                "aws_db_instance.main",
                ["delete", "create"],
                {"identifier": "old", "password": "p1"},
                {"identifier": "new", "password": "p2"},
                replace_paths=[["identifier"]],
                before_sensitive={"password": True},
                after_sensitive={"password": True},
            ),
            resource_change(
                "aws_sqs_queue.gone", ["delete"], {"name": "q"}, None, action_reason="delete_because_no_resource_config"
            ),
            resource_change("aws_s3_bucket.data", ["delete"], {"bucket": "d"}, None),
            resource_change(
                "aws_sqs_queue.work", ["no-op"], {"name": "q"}, {"name": "q"}, previous_address="aws_sqs_queue.jobs"
            ),
            resource_change("aws_iam_role.kept", ["forget"], {"name": "r"}, None),
            {**resource_change("data.aws_ami.latest", ["read"], None, {"id": "x"}), "mode": "data"},
        ],
        "output_changes": {
            "url": {"actions": ["delete"]},
            "same": {"actions": ["no-op"]},
            "new": {"actions": ["create"]},
        },
        "resource_drift": [resource_change("aws_instance.web", ["update"], {"type": "t3.micro"}, {"type": "t3.small"})],
    }
    found = plan.read(json.dumps(document), "plan.json")
    assert found.source == "plan"
    changes = by_address(found.changes)
    assert {address: change.action for address, change in changes.items()} == {
        "aws_db_instance.main": "replace",
        "aws_s3_bucket.data": "remove",
        "aws_sqs_queue.gone": "remove",
        "aws_instance.web": "change",
        "aws_sqs_queue.work": "move",
        "aws_iam_role.kept": "forget",
        "aws_instance.new": "add",
        "output.url": "remove",
        "output.new": "add",
    }
    database = changes["aws_db_instance.main"]
    assert codes(database) == ["replaces-data"] and "because `identifier` changed" in database.signals[0].message
    assert {a.path: (a.before, a.after) for a in database.attributes} == {
        "identifier": ('"old"', '"new"'),
        "password": ("(sensitive)", "(sensitive)"),
    }
    assert codes(changes["aws_s3_bucket.data"]) == ["destroys-data"]
    assert "no longer in the configuration" in changes["aws_sqs_queue.gone"].signals[0].message
    assert [(a.path, a.before, a.after) for a in changes["aws_instance.web"].attributes] == [
        ("ami", '"ami-1"', '"ami-2"')
    ]
    assert ("id", None, "(known after apply)") in [
        (a.path, a.before, a.after) for a in changes["aws_instance.new"].attributes
    ]
    assert [n.code for n in found.notes] == ["drift"] and "aws_instance.web" in found.notes[0].message
    assert "p1" not in json.dumps([asdict(a) for c in found.changes for a in c.attributes])


def test_a_secret_nested_inside_an_attribute_is_hidden_whole() -> None:
    document = {
        "resource_changes": [
            resource_change(
                "aws_ecs_task_definition.app",
                ["update"],
                {"container": [{"name": "app", "token": "s3cr3t-old"}]},
                {"container": [{"name": "app", "token": "s3cr3t-new"}]},
                before_sensitive={"container": [{"token": True}]},
                after_sensitive={"container": [{"token": True}]},
            )
        ]
    }
    (change,) = plan.read(json.dumps(document)).changes
    assert [(a.path, a.before, a.after) for a in change.attributes] == [("container", "(sensitive)", "(sensitive)")]


@pytest.mark.parametrize(
    ("text", "message"),
    [("not json", "is not JSON"), ("[1, 2]", "is not a Terraform plan"), ('{"hello": 1}', "is not a Terraform plan")],
)
def test_what_is_not_a_plan_says_how_to_make_one(text: str, message: str) -> None:
    with pytest.raises(plan.PlanError, match=message) as error:
        plan.read(text, "p.json")
    assert "terraform show -json" in str(error.value)


def test_an_empty_plan() -> None:
    assert plan.read('{"format_version": "1.2", "resource_changes": []}').changes == []
