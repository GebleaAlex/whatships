"""Second review, what a range of commits is taken to ship. Each test failed when it was written and says what should happen."""

from __future__ import annotations

import json

import pytest

from whatships.cli import main
from whatships.config import Config
from whatships.report import build

from .conftest import Sandbox

DATABASE = 'resource "aws_db_instance" "%s" {\n  engine = "postgres"\n%s}\n'
QUEUE = 'resource "aws_sqs_queue" "jobs" {\n  name = "%s"\n}\n'


def promote(flow: Sandbox) -> None:
    flow.checkout("stage")
    flow.git("merge", "-q", "develop")


def test_terraform_that_production_already_has_is_not_reported_again(flow: Sandbox) -> None:
    # A promotion that removed a database was squashed into main: production has applied it.
    # The next promotion changes a queue in another file of the same directory.
    # Today the files are filtered to what still differs between main and stage (only app.tf), but
    # the Terraform reader then compares the whole directory between the merge base and stage: the
    # database is reported as destroyed by the next apply, at the attention level, a second time.
    # The note above it says "the migrations, infrastructure and settings below leave it out".
    # Should: a directory is compared between what production has (main) and stage, or the
    # entities of files that no longer differ are left out.
    flow.commit("base", {"infra/db.tf": DATABASE % ("old", ""), "infra/app.tf": QUEUE % "a"})
    for branch in ("stage", "main"):
        flow.checkout(branch)
        flow.git("merge", "-q", "develop")
    flow.feature("drop-db", {"infra/db.tf": "# gone\n"})
    flow.pull_request(1, "drop-db", "Drop the old database", into="develop")
    promote(flow)
    flow.checkout("main")
    flow.git("merge", "-q", "--squash", "stage")
    flow.git("commit", "-q", "-m", "Promote (#10)")
    flow.feature("queue", {"infra/app.tf": QUEUE % "b"})
    flow.pull_request(2, "queue", "Rename the queue", into="develop")
    promote(flow)

    report = build(flow.repo, "main", "stage", Config())
    assert "already-shipped" in [note.code for note in report.notes]
    assert [change.address for change in report.infrastructure.changes] == ["aws_sqs_queue.jobs"]
    assert report.level != "attention"


def test_a_configuration_that_ignores_itself_cannot_change_the_rules_quietly(flow: Sandbox) -> None:
    # SECURITY.md: "The promotion cannot quietly change the rules. When it changes .whatships.toml
    # (what is ignored, what is watched), the report says so."
    # Today the list of changed files is filtered by `ignore` before the check for a changed
    # configuration is made. A promotion that adds `ignore = ["*.toml", "infra/**"]` hides the
    # removed database and its own configuration file with it: no "rules-changed" note.
    # Should: the configuration files are looked for among all changed files, ignored or not.
    flow.commit("base", {"infra/main.tf": DATABASE % ("main", "")})
    for branch in ("stage", "main"):
        flow.checkout(branch)
        flow.git("merge", "-q", "develop")
    flow.checkout("develop")
    flow.commit("tidy", {".whatships.toml": 'ignore = ["*.toml", "infra/**"]\n', "infra/main.tf": "# gone\n"})
    promote(flow)  # the work tree is now at stage, with the new configuration in it, as in CI
    report = build(flow.repo, "main", "stage")
    assert report.infrastructure.changes == []  # the rule works as written ...
    assert "rules-changed" in [note.code for note in report.notes]  # ... and the report has to say it changed


def test_a_pull_request_number_no_integer_can_hold_is_not_a_traceback(
    flow: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    # A commit subject is written by whoever can push: "Fix (#999...9)" with five thousand digits.
    # Today int() refuses a number that long (ValueError: Exceeds the limit (4300 digits) for
    # integer string conversion) inside read_subject, and the command dies with a traceback.
    # Should: such a commit is not a pull request; the report is made (the same for the numbers
    # read from "Merge pull request #N", "Merged PR N", "!N" and "revert-N-").
    flow.commit("Fix (#" + "9" * 5000 + ")", {"a.py": "1\n"})
    promote(flow)
    try:
        code = main(["-C", str(flow.path), "--base", "main", "--head", "stage", "--no-github"])
    except ValueError as error:
        pytest.fail(f"a traceback instead of a report: {str(error)[:80]}")
    assert code == 0 and "What ships" in capsys.readouterr().out


def test_what_a_pull_request_merge_brought_did_not_arrive_without_a_pull_request(
    flow: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    # `--merge COMMIT` (and `--last`, when the newest merge on the base is a hotfix's pull request
    # and not a promotion) reports what one merge commit brought in. The merge commit itself is
    # left out of the range, and with it the only place that names the pull request.
    # Today: "0 pull requests, 1 commit without one" and the check "1 commit reached `fix-totals`
    # without a pull request", for a commit that arrived through pull request #7.
    # Should: the commits a pull request's own merge brought are that pull request's.
    flow.feature("fix-totals", {"a.py": "1\n"})
    merge = flow.pull_request(7, "fix-totals", "Fix the totals", into="develop")
    assert main(["-C", str(flow.path), "--merge", merge, "--format", "json", "--no-github"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["direct_commits"] == [], [commit["subject"] for commit in report["direct_commits"]]
    assert "direct-commits" not in [note["code"] for note in report["notes"]]
