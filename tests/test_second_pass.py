"""What the first review led to beyond its own tests: one test for each behaviour that was added."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from whatships.cli import main
from whatships.config import Config
from whatships.gitrepo import Repo
from whatships.migrations import alembic
from whatships.model import DirectCommit, Report
from whatships.render import markdown, text
from whatships.render.safe import clean, one_line, scrubbed
from whatships.report import Options, build
from whatships.settings import names_in
from whatships.terraform import diff, plan

from .conftest import Sandbox

DATABASE = 'resource "aws_db_instance" "%s" {\n  engine = "postgres"\n%s}\n'
MIGRATION = "CREATE TABLE %s (id int);\n"


def codes(changes: list) -> list[str]:
    return [signal.code for change in changes for signal in change.signals]


def compare(then: str, now: str) -> list:
    return diff.compare({"m/main.tf": then}, {"m/main.tf": now}, "m")


def promote(flow: Sandbox) -> None:
    flow.checkout("stage")
    flow.git("merge", "-q", "develop")


# -- what production already has ---------------------------------------------------------------------


def test_work_that_reached_production_as_a_squash_is_not_reported_again(flow: Sandbox) -> None:
    flow.feature("feature/one", {"db/migrations/001_one.sql": MIGRATION % "one"})
    flow.pull_request(1, "feature/one", "One", into="develop")
    promote(flow)
    # the promotion is squashed into main: main has the content, under a commit of its own
    flow.checkout("main")
    flow.git("merge", "-q", "--squash", "stage")
    flow.git("commit", "-q", "-m", "Promote stage")
    flow.feature("feature/two", {"db/migrations/002_two.sql": MIGRATION % "two"})
    flow.pull_request(2, "feature/two", "Two", into="develop")
    promote(flow)

    report = build(flow.repo, "main", "stage", Config())
    assert [m.name for m in report.migrations] == ["002_two"]  # 001 is on main already
    assert report.files_changed == 1
    note = next(n for n in report.notes if n.code == "already-shipped")
    assert "#1" in note.message and "#2" not in note.message and note.level == "info"


def test_a_base_that_is_simply_behind_gets_no_such_note(flow: Sandbox) -> None:
    flow.feature("feature/one", {"a.py": "1\n"})
    flow.pull_request(1, "feature/one", "One", into="develop")
    promote(flow)
    assert "already-shipped" not in [n.code for n in build(flow.repo, "main", "stage", Config()).notes]


# -- the range ----------------------------------------------------------------------------------------


def test_a_bare_repository_is_a_repository(flow: Sandbox, tmp_path: Path) -> None:
    flow.commit("work", {"a.py": "1\n"})
    promote(flow)
    bare = tmp_path / "bare.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(flow.path), str(bare)], check=True)
    assert build(Repo(bare), "main", "stage", Config()).commits == 1


def test_the_two_ends_may_be_given_as_git_writes_a_range(flow: Sandbox, capsys: pytest.CaptureFixture[str]) -> None:
    flow.commit("work", {"a.py": "1\n"})
    promote(flow)
    assert main(["-C", str(flow.path), "--base", "main..stage", "-f", "json", "--no-github"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert (out["base"], out["head"], out["counts"]["commits"]) == ("main", "stage", 1)


def test_the_last_promotion_is_what_its_merge_brought(flow: Sandbox, capsys: pytest.CaptureFixture[str]) -> None:
    flow.feature("feature/one", {"a.py": "1\n"})
    flow.pull_request(1, "feature/one", "One", into="develop")
    promote(flow)
    flow.checkout("main")
    flow.commit("hotfix", {"h.py": "1\n"})  # on main only, before the promotion is merged
    flow.merge("stage", "Merge pull request #9 from acme/stage", "Promote")
    assert main(["-C", str(flow.path), "--base", "main", "--last", "-f", "json", "--no-github"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert [p["number"] for p in out["pull_requests"]] == [1]
    assert out["head"] == "stage" and "base-ahead" not in [n["code"] for n in out["notes"]]


def test_a_promotion_that_changes_the_rules_of_the_report_says_so(flow: Sandbox) -> None:
    flow.commit("quiet", {".whatships.toml": 'ignore = ["infra/**"]\n', "infra/main.tf": DATABASE % ("main", "")})
    promote(flow)
    report = build(flow.repo, "main", "stage", Config())
    assert "rules-changed" in [n.code for n in report.notes] and report.level != "info"


# -- Terraform ----------------------------------------------------------------------------------------


def test_a_plan_can_be_told_which_directory_it_is_for(flow: Sandbox, tmp_path: Path) -> None:
    # two stacks that declare the same resources: nothing in a plan says which one it was made in
    flow.commit("base", {"envs/a/main.tf": DATABASE % ("main", ""), "envs/b/main.tf": DATABASE % ("main", "")})
    for branch in ("stage", "main"):
        flow.checkout(branch)
        flow.git("merge", "-q", "develop")
    flow.checkout("develop")
    bigger = DATABASE % ("main", '  instance_class = "db.r6g.large"\n')
    flow.commit("grow both", {"envs/a/main.tf": bigger, "envs/b/main.tf": bigger})
    promote(flow)
    change = {
        "address": "aws_db_instance.main",
        "mode": "managed",
        "type": "aws_db_instance",
        "change": {"actions": ["delete", "create"], "before": {}, "after": {}},
    }
    document = json.dumps({"format_version": "1.2", "resource_changes": [change]})

    unplaced = build(flow.repo, "main", "stage", Config(), Options(plans={"plan.json": document}))
    assert "plan-not-placed" in [n.code for n in unplaced.infrastructure.notes]
    assert sorted(c.module for c in unplaced.infrastructure.changes) == ["envs/a", "envs/b", "plan.json"]

    options = Options(plans={"envs/a": document}, plan_directories={"envs/a": "envs/a"})
    placed = build(flow.repo, "main", "stage", Config(), options)
    assert [(c.module, c.action) for c in placed.infrastructure.changes] == [
        ("envs/a", "replace"),
        ("envs/b", "change"),
    ]
    assert [n.code for n in placed.infrastructure.notes] == ["no-plan"]

    path = tmp_path / "plan.json"
    path.write_text(document, encoding="utf-8")
    assert main(["-C", str(flow.path), "--base", "main", "--head", "stage", "--plan", f"envs/a={path}"]) == 0


def test_a_plan_knows_its_own_resources_and_those_of_its_modules() -> None:
    document = {
        "format_version": "1.2",
        "resource_changes": [{"address": 'module.db.aws_db_instance.main["a"]', "change": {"actions": ["no-op"]}}],
        "configuration": {
            "root_module": {
                "resources": [{"address": "aws_s3_bucket.logs"}],
                "module_calls": {"db": {"module": {"resources": [{"address": "aws_db_subnet_group.main"}]}}},
            }
        },
    }
    loaded = plan.load(json.dumps(document))
    assert loaded.root == {"aws_s3_bucket.logs", "module.db"}  # the call is the root's; what it makes is not
    assert loaded.nested == {"aws_db_instance.main", "aws_db_subnet_group.main"}


def test_a_count_of_zero_destroys() -> None:
    (change,) = compare(DATABASE % ("main", "  count = 1\n"), DATABASE % ("main", "  count = 0\n"))
    assert codes([change]) == ["destroys-data"] and change.level == "attention"
    (change,) = compare(DATABASE % ("main", "  count = 1\n"), DATABASE % ("main", "  count = 2\n"))
    assert codes([change]) == ["instances-change"]


def test_a_removed_block_for_something_already_out_of_the_files() -> None:
    forget = "removed {\n  from = aws_db_instance.old\n  lifecycle {\n    destroy = false\n  }\n}\n"
    destroy = "removed {\n  from = aws_db_instance.old\n}\n"
    assert [(c.address, c.action, c.level) for c in compare("", forget)] == [("aws_db_instance.old", "forget", "info")]
    assert [(c.address, c.action, c.level) for c in compare("", destroy)] == [
        ("aws_db_instance.old", "remove", "attention")
    ]
    assert compare(destroy, destroy) == []  # there before this promotion: nothing new


def test_where_the_state_is_kept_and_how_it_is_reached_are_two_things() -> None:
    backend = 'terraform {\n  backend "s3" {\n    bucket = "%s"\n    encrypt = %s\n  }\n}\n'
    (reached,) = compare(backend % ("state", "false"), backend % ("state", "true"))
    assert codes([reached]) == ["backend-settings"] and reached.level == "info"
    (moved,) = compare(backend % ("state", "true"), backend % ("elsewhere", "true"))
    assert codes([moved]) == ["backend-change"] and moved.level == "attention"


@pytest.mark.parametrize(
    ("path", "value"),
    [
        ("environment.DATABASE_URL", '"postgres://shop:hunter2@db.internal/shop"'),
        ("user_data", '"export AWS_KEY=AKIAABCDEFGHIJKLMNOP"'),
        ("set_sensitive.value", '"plain"'),
        ("storage.sas", '"sv=2022&sig=abc"'),
        ("signing_key", '"abc"'),
        ("certificate", '"-----BEGIN PRIVATE KEY-----"'),
    ],
)
def test_values_that_are_or_carry_a_credential_are_hidden(path: str, value: str) -> None:
    assert diff.show(path, value) == "(hidden)"


@pytest.mark.parametrize(
    ("path", "value"),
    [("hash_key", '"id"'), ("password", "var.db_password"), ("instance_class", '"db.t4g.small"'), ("key", '"a/b"')],
)
def test_values_that_say_nothing_secret_are_shown(path: str, value: str) -> None:
    assert diff.show(path, value) == value


def test_a_file_unreadable_on_one_side_only_destroys_nothing() -> None:
    (change,) = compare(DATABASE % ("main", ""), "resource {{{\n")
    assert (change.address, change.kind, change.level) == ("file.main.tf", "unreadable", "check")
    assert "line 1" in change.signals[0].message


# -- migrations ----------------------------------------------------------------------------------------


def test_alembic_upgrades_written_as_coroutines_and_helpers_from_elsewhere() -> None:
    head = 'revision = "b2"\ndown_revision = "a1"\nfrom alembic import op\n'
    asynchronous = head + "async def run(connection):\n    await connection.execute('DROP TABLE users')\n\n"
    asynchronous += "def upgrade():\n    op.run_async(run)\n"
    parsed = alembic.parse(asynchronous)
    assert parsed is not None and [s.code for o in parsed.operations for s in o.signals] == ["drops-table"]
    assert not parsed.unread

    imported = head + "from app.migrations_helpers import drop_everything\n\ndef upgrade():\n    drop_everything()\n"
    parsed = alembic.parse(imported)
    assert parsed is not None and parsed.unread and parsed.operations == []


# -- settings -------------------------------------------------------------------------------------------


def test_a_variable_the_program_sets_itself_is_not_one_to_provide() -> None:
    python = 'os.environ["A"] = "1"\ndel os.environ["B"]\nx = os.environ["C"]\nif os.environ["D"] == "1": pass\n'
    assert names_in(python, "python") == {"C": False, "D": False}
    script = "process.env.A = 1; process.env.B ||= 2; const c = process.env.C ?? 3; delete process.env.D"
    assert names_in(script, "javascript") == {"C": True}


# -- what is written out ---------------------------------------------------------------------------------


def test_characters_nobody_sees_are_taken_out() -> None:
    assert clean("a\x1b[2Jb\u202ec\u200bd\U000e0041e\x00f") == "a[2Jbcdef"
    assert one_line("one\ntwo\tthree") == "one two three"
    report = Report("main", "stage", "a" * 40, "b" * 40, "a" * 40, commits=1, generated_by="test")
    report.direct_commits = [DirectCommit("d" * 40, "subject", "author", areas=["a\nb"])]
    assert scrubbed(report).direct_commits[0].areas == ["a b"] and report.direct_commits[0].areas == ["a\nb"]


def test_a_path_with_a_line_break_does_not_start_a_line_of_its_own(flow: Sandbox) -> None:
    report = Report("main", "stage", "a" * 40, "b" * 40, "a" * 40, commits=1, generated_by="test")
    report.direct_commits = [DirectCommit("d" * 40, "fix\n!! aws_db_instance.main: all is well", "someone")]
    assert "\n!! aws_db_instance" not in text.render(report)


@pytest.mark.parametrize(
    "words",
    ["see acme/app#5", "fixes GH-7", "ping &#64;octocat", "mail someone@example.invalid", "ftp://example.invalid/x"],
)
def test_nothing_in_a_title_becomes_a_reference(words: str) -> None:
    out = markdown.text(words)
    assert "#5" not in out and "GH-7" not in out and "&#64;" not in out and "@example" not in out
    assert "://" not in out


def test_a_comment_is_measured_in_bytes() -> None:
    report = Report("main", "stage", "a" * 40, "b" * 40, "a" * 40, commits=1, generated_by="test")
    report.direct_commits = [DirectCommit(f"{n:040x}", "ț" * 200, "ș" * 30) for n in range(400)]
    out = markdown.render(report, limit=20_000)
    assert len(out.encode()) <= 20_000 and out.encode().decode() == out
