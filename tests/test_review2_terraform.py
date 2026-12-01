"""Second review, the Terraform readers. Each test failed when it was written and says what should happen instead."""

from __future__ import annotations

import json
import subprocess

from whatships.config import Config
from whatships.report import Options, build
from whatships.terraform import diff

from .conftest import Sandbox

DATABASE = 'resource "aws_db_instance" "%s" {\n  engine = "postgres"\n%s}\n'
BUCKET = 'resource "aws_s3_bucket" "%s" {\n  bucket = "%s"\n}\n'
SECRET = "hunter2-hunter2"


def compare(then: str, now: str, name: str = "main.tf") -> list:
    return diff.compare({f"m/{name}": then}, {f"m/{name}": now}, "m")


def everything_said(changes: list) -> str:
    """Every word a renderer would print for these changes."""
    said = []
    for change in changes:
        said.append(change.address)
        said += [signal.message for signal in change.signals]
        said += [f"{a.path} {a.before} {a.after}" for a in change.attributes]
    return "\n".join(said)


def on_production(flow: Sandbox, files: dict[str, str | None]) -> None:
    """Commit ``files`` and bring them to stage and main, then go back to develop."""
    flow.commit("base", files)
    for branch in ("stage", "main"):
        flow.checkout(branch)
        flow.git("merge", "-q", "develop")
    flow.checkout("develop")


def promote(flow: Sandbox) -> None:
    flow.checkout("stage")
    flow.git("merge", "-q", "develop")


def unchanged(address: str) -> dict:
    return {"address": address, "mode": "managed", "type": address.split(".")[0], "change": {"actions": ["no-op"]}}


# -- a plan standing in for the files ----------------------------------------------------------------


def test_a_plan_that_still_declares_a_removed_database_does_not_hide_its_removal(flow: Sandbox) -> None:
    # The promotion removes the database from envs/prod. The plan given was made from other files
    # (an earlier commit, or the staging stack that declares the same names): its own configuration
    # still declares aws_db_instance.main and it plans no change for it.
    # Today: the plan "fits" envs/prod by its resource names, the reading of the files is thrown
    # away, the plan lists nothing, and the report has no infrastructure change and no note at all.
    # Should: a plan whose configuration still declares what the files removed was not made from
    # these files; the files' reading (the destroyed database) is kept, or the mismatch is said.
    on_production(flow, {"envs/prod/main.tf": DATABASE % ("main", "") + BUCKET % ("assets", "a")})
    flow.commit("drop the database", {"envs/prod/main.tf": BUCKET % ("assets", "b")})
    promote(flow)
    document = json.dumps(
        {
            "format_version": "1.2",
            "resource_changes": [unchanged("aws_db_instance.main"), unchanged("aws_s3_bucket.assets")],
            "configuration": {
                "root_module": {"resources": [{"address": "aws_db_instance.main"}, {"address": "aws_s3_bucket.assets"}]}
            },
        }
    )
    report = build(flow.repo, "main", "stage", Config(), Options(plans={"plan.json": document}))
    told = [change.address for change in report.infrastructure.changes]
    told += [note.code for note in report.infrastructure.notes]
    assert "aws_db_instance.main" in told or "plan-not-placed" in told, told


def test_one_shared_resource_name_does_not_make_a_plan_stand_in_for_a_stack(flow: Sandbox) -> None:
    # stacks/db loses its database and changes a security group called "this". The only plan given
    # is the network stack's, which also has an aws_security_group.this and knows no database.
    # Today: one of the two changed names is in the plan, half is enough, the plan replaces the
    # reading of stacks/db, and the destroyed database is gone from the report without a word.
    # Should: a plan that says nothing about a resource the files remove does not silence it.
    group = 'resource "aws_security_group" "this" {\n  name = "%s"\n}\n'
    on_production(flow, {"stacks/db/main.tf": DATABASE % ("main", "") + group % "a"})
    flow.commit("drop the database", {"stacks/db/main.tf": group % "b"})
    promote(flow)
    document = json.dumps(
        {"format_version": "1.2", "resource_changes": [unchanged("aws_security_group.this"), unchanged("aws_vpc.this")]}
    )
    report = build(flow.repo, "main", "stage", Config(), Options(plans={"network.json": document}))
    assert "aws_db_instance.main" in [change.address for change in report.infrastructure.changes]


def test_a_plan_for_the_root_directory_is_not_a_plan_for_every_stack(flow: Sandbox) -> None:
    # `--plan .=plan.json`: the plan was made in the root of the repository. other/ is another stack.
    # Today: "." covers every directory, so the database removed from other/ leaves the report.
    # Should: as when the plan finds its directory by itself, a directory beneath is covered only
    # when the plan knows its resources (a module of the stack); other stacks keep their files.
    on_production(flow, {"main.tf": BUCKET % ("assets", "a"), "other/main.tf": DATABASE % ("main", "")})
    flow.commit("drop the database", {"main.tf": BUCKET % ("assets", "b"), "other/main.tf": "# gone\n"})
    promote(flow)
    update = {
        "address": "aws_s3_bucket.assets",
        "mode": "managed",
        "type": "aws_s3_bucket",
        "change": {"actions": ["update"], "before": {"bucket": "a"}, "after": {"bucket": "b"}},
    }
    document = json.dumps({"format_version": "1.2", "resource_changes": [update]})
    options = Options(plans={".": document}, plan_directories={".": "."})
    report = build(flow.repo, "main", "stage", Config(), options)
    assert "aws_db_instance.main" in [change.address for change in report.infrastructure.changes]


# -- secrets -------------------------------------------------------------------------------------------


def test_a_key_named_like_a_secret_is_hidden_inside_a_call_or_a_list() -> None:
    # SECURITY.md: values named like secrets are hidden "at any depth".
    # Today only maps written out as { } are followed, three levels deep. A password inside
    # jsonencode({...}), inside a list of objects, or four maps down is printed.
    # Should: a value whose text holds a key named like a secret is hidden.
    empty = 'resource "aws_ssm_parameter" "p" {\n}\n'
    for written in (
        f'value = jsonencode({{ username = "admin", password = "{SECRET}" }})',
        f'users = [{{ name = "admin", password = "{SECRET}" }}]',
        f'settings = {{ a = {{ b = {{ c = {{ password = "{SECRET}" }} }} }} }}',
    ):
        changes = compare(empty, 'resource "aws_ssm_parameter" "p" {\n  %s\n}\n' % written)
        assert SECRET not in everything_said(changes), written


def test_the_value_of_a_resource_that_is_a_secret_is_hidden() -> None:
    # README: hidden when "named like a secret anywhere in its path". The path starts at the
    # resource: azurerm_key_vault_secret.db.value, kubernetes_secret.app.data.stripe.
    # Today the type of the resource is not looked at and both values are printed.
    # Should: the value of a resource whose type says it is a secret is hidden.
    vault = 'resource "azurerm_key_vault_secret" "db" {\n  name  = "db"\n  value = "%s"\n}\n' % SECRET
    assert SECRET not in everything_said(compare("", vault))
    kubernetes = 'resource "kubernetes_secret" "app" {\n  data = {\n    stripe = "%s"\n  }\n}\n' % SECRET
    assert SECRET not in everything_said(compare("", kubernetes))


def test_a_password_made_of_digits_is_hidden() -> None:
    # Today a value that is only digits counts as "saying nothing secret" (meant for a token's
    # lifetime or a password's length), so `password = 31415926` is printed.
    # Should: an attribute that is itself called password, secret or token hides a number too.
    changes = compare("", 'resource "postgresql_role" "app" {\n  name     = "app"\n  password = 3141592653\n}\n')
    assert "3141592653" not in everything_said(changes)


def test_a_file_that_cannot_be_read_does_not_have_its_content_quoted() -> None:
    # README: "values in .tfvars are never shown". The message of a file that could not be read
    # quotes the reader's error, and the error quotes the text it stopped at.
    # Today: "`prod.tfvars` could not be read as Terraform (line 2: expected = or { after
    # 'hunter2-hunter2')" goes into the report, for a value written on the line after its name.
    # Should: the message says where the reader stopped (the line), not what it found there.
    changes = compare("region = 1\n", f'db_password =\n  "{SECRET}"\n', name="prod.tfvars")
    assert changes and SECRET not in everything_said(changes)
    changes = compare("region = 1\n", "export TF_VAR_pw=hunter2secret\n", name="prod.tfvars")
    assert changes and "hunter2" not in everything_said(changes)


# -- files that are not read ---------------------------------------------------------------------------


def test_opentofu_files_are_read(flow: Sandbox) -> None:
    # README: "Terraform and OpenTofu". OpenTofu reads main.tofu (and prefers it to main.tf).
    # Today only *.tf is looked at: a database removed from a .tofu file is not in the report,
    # and the report has no infrastructure section at all.
    # Should: .tofu files are read like .tf files (or at least named as not read).
    on_production(flow, {"infra/main.tofu": DATABASE % ("main", "")})
    flow.commit("drop the database", {"infra/main.tofu": "# gone\n"})
    promote(flow)
    infrastructure = build(flow.repo, "main", "stage", Config()).infrastructure
    assert infrastructure.changes or infrastructure.other_files or infrastructure.notes


def test_a_directory_whose_name_git_reads_as_pathspec_magic_is_still_read(flow: Sandbox) -> None:
    # A directory may be called ":!prod" (not on Windows, hence the index is written directly).
    # `git ls-tree -- ":!prod"` reads that as pathspec magic and fails with status 128, which
    # list_files takes for "no files there".
    # Today: both sides of the directory read as empty, and the removed database is not reported.
    # Should: the directory is read (GIT_LITERAL_PATHSPECS, or ":(literal)"), or the failure is said.
    def stage(content: str) -> None:
        blob = subprocess.run(
            ["git", "-C", str(flow.path), "hash-object", "-w", "--stdin"],
            input=content.encode(),
            capture_output=True,
            check=True,
        ).stdout.decode()
        entry = f"100644,{blob.strip()},:!prod/main.tf"
        flow.git("-c", "core.protectNTFS=false", "update-index", "--add", "--cacheinfo", entry)

    stage(DATABASE % ("main", ""))
    flow.git("commit", "-q", "-m", "base")
    flow.git("branch", "-f", "main", "develop")
    stage("# gone\n")
    flow.git("commit", "-q", "-m", "drop the database")
    flow.git("branch", "-f", "stage", "develop")
    report = build(flow.repo, "main", "stage", Config())
    assert report.files_changed == 1
    assert "aws_db_instance.main" in [change.address for change in report.infrastructure.changes]
