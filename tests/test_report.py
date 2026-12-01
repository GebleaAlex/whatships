"""A whole promotion, from two branches to the report in every format, and the command around it."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from whatships import __version__
from whatships.cli import main
from whatships.config import Config
from whatships.github import GitHub, GitHubError, enricher
from whatships.model import Report
from whatships.render import markdown, slack
from whatships.render import text as plain
from whatships.report import Options, build

from .conftest import Sandbox

MIGRATION = """from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("orders", "0001_initial")]
    operations = [
        migrations.RemoveField(model_name="order", name="legacy_ref"),
        migrations.AddField(model_name="order", name="total", field=models.IntegerField(default=0)),
    ]
"""
INITIAL = """from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = []
    operations = [
        migrations.CreateModel(name="Order", fields=[("id", models.BigAutoField(primary_key=True)), ("legacy_ref", models.CharField(max_length=9))]),
    ]
"""
QUEUE = 'resource "aws_sqs_queue" "jobs" {\n  name = "%s"\n}\n'
BUCKET = 'resource "aws_s3_bucket" "uploads" {\n  bucket = "uploads"\n}\n'


@pytest.fixture
def promotion(flow: Sandbox) -> Sandbox:
    """main ← stage ← develop, with a promotion ready on stage that has a bit of everything."""
    flow.checkout("main")
    flow.commit(
        "production as it is",
        {
            "apps/orders/migrations/__init__.py": "",
            "apps/orders/migrations/0001_initial.py": INITIAL,
            "infra/main.tf": QUEUE % "jobs" + BUCKET,
            "apps/orders/views.py": "x = 1\n",
            ".env.example": "DATABASE_URL=\n",
        },
    )
    for branch in ("develop", "stage"):
        flow.checkout(branch)
        flow.git("merge", "-q", "--ff-only", "main")
    flow.feature(
        "feature/ABC-12-totals",
        {"apps/orders/migrations/0002_totals.py": MIGRATION, "apps/orders/views.py": "x = 2\n"},
        author="Ana Pop",
    )
    flow.pull_request(41, "feature/ABC-12-totals", "Order totals | with a pipe and @someone", into="develop")
    flow.feature("feature/infra", {"infra/main.tf": QUEUE % "work"}, author="Dan Radu")
    flow.pull_request(42, "feature/infra", "Rename the queue, drop the bucket", into="develop")
    flow.feature(
        "feature/pay",
        {"apps/pay/client.py": 'import os\nKEY = os.environ["PAYMENTS_KEY"]\n', "requirements.txt": "requests\n"},
        author="Ana Pop",
    )
    flow.squash(43, "feature/pay", "Payments client", into="develop", author="Ana Pop")
    flow.checkout("develop")
    flow.commit("typo fixed directly", {"apps/orders/views.py": "x = 3\n"}, author="Eve")
    flow.pull_request(50, "develop", "Release", into="stage")
    return flow


def test_everything_that_ships(promotion: Sandbox) -> None:
    report = build(promotion.repo, "main", "stage", Config(ticket_url="https://t.example/{ticket}"))

    assert (report.base, report.head, report.commits) == ("main", "stage", 7)
    assert [(p.number, p.kind, p.author, p.touches) for p in report.pull_requests] == [
        (43, "squash", "Ana Pop", ["settings"]),
        (42, "merge", "Dan Radu", ["infrastructure"]),
        (41, "merge", "Ana Pop", ["migrations"]),
    ]
    assert report.pull_requests[2].tickets == ["ABC-12"]
    assert [p.number for p in report.promotions] == [50]
    assert [(c.subject, c.author) for c in report.direct_commits] == [("typo fixed directly", "Eve")]

    (migration,) = report.migrations
    assert (migration.app, migration.name, migration.pull_requests, migration.level) == (
        "orders",
        "0002_totals",
        [41],
        "attention",
    )

    infrastructure = {c.address: (c.action, c.level, c.pull_requests) for c in report.infrastructure.changes}
    assert infrastructure == {
        "aws_s3_bucket.uploads": ("remove", "attention", [42]),
        "aws_sqs_queue.jobs": ("change", "info", [42]),
    }

    assert [(s.name, s.action, s.has_default, s.pull_requests) for s in report.settings] == [
        ("PAYMENTS_KEY", "added", False, [43])
    ]
    assert [(w.name, w.files) for w in report.watched] == [("Dependencies", ["requirements.txt"])]
    assert [n.code for n in report.notes] == ["direct-commits"]
    assert report.level == "attention" and report.files_changed == 5
    counts = report.to_dict()["counts"]
    assert counts == {
        "commits": 7,
        "pull_requests": 3,
        "direct_commits": 1,
        "migrations": 1,
        "infrastructure_changes": 2,
        "settings": 1,
        "attention": 2,
        "check": 1,
    }


def test_nothing_to_ship_and_production_ahead(promotion: Sandbox) -> None:
    repo = promotion.repo
    same = build(repo, "stage", "stage")
    assert same.is_empty and [n.code for n in same.notes] == ["nothing-to-ship"] and same.level == "info"
    behind = build(repo, "stage", "main")
    assert behind.is_empty and "already has everything" in behind.notes[0].message

    promotion.checkout("main")
    promotion.commit("hotfix on production", {"apps/orders/views.py": "x = 9\n"}, author="Eve")
    report = build(repo, "main", "stage")
    assert [c.subject for c in report.behind] == ["hotfix on production"]
    assert "base-ahead" in [n.code for n in report.notes]


def test_after_the_promotion_is_merged_the_report_is_the_same(promotion: Sandbox) -> None:
    before = build(promotion.repo, "main", "stage")
    merge = promotion.pull_request(60, "stage", "Promote", into="main")
    after = build(promotion.repo, f"{merge}^1", f"{merge}^2")
    assert [p.number for p in after.pull_requests] == [p.number for p in before.pull_requests]
    assert after.to_dict()["counts"] == before.to_dict()["counts"]
    assert after.behind == []  # the merge commit itself is not a hotfix


def test_branches_with_no_common_history(sandbox: Sandbox) -> None:
    sandbox.commit("one", {"a.txt": "a\n"})
    sandbox.git("checkout", "-q", "--orphan", "other")
    sandbox.commit("two", {"b.txt": "b\n"})
    report = build(sandbox.repo, "main", "other")
    assert [n.code for n in report.notes][0] == "unrelated-histories" and report.level == "attention"


def test_ignored_files_do_not_count(promotion: Sandbox) -> None:
    report = build(promotion.repo, "main", "stage", Config(ignore=["apps/orders/**", "infra/**"]))
    assert report.migrations == [] and report.infrastructure.changes == [] and report.files_changed == 2


def test_a_plan_replaces_the_reading_of_the_files(promotion: Sandbox) -> None:
    document = {
        "format_version": "1.2",
        "resource_changes": [
            {
                "address": "aws_s3_bucket.uploads",
                "mode": "managed",
                "type": "aws_s3_bucket",
                "name": "uploads",
                "change": {"actions": ["delete"], "before": {"bucket": "uploads"}, "after": None},
            },
            {
                "address": "aws_sqs_queue.jobs",
                "mode": "managed",
                "type": "aws_sqs_queue",
                "name": "jobs",
                "change": {"actions": ["update"], "before": {"name": "jobs"}, "after": {"name": "work"}},
            },
        ],
    }
    report = build(promotion.repo, "main", "stage", options=Options(plans={"prod.json": json.dumps(document)}))
    assert report.infrastructure.source == "plan" and report.infrastructure.notes == []
    assert [(c.address, c.action, c.module) for c in report.infrastructure.changes] == [
        ("aws_s3_bucket.uploads", "remove", "prod.json"),
        ("aws_sqs_queue.jobs", "change", "prod.json"),
    ]

    # a plan that does not know the queue was not made from these files: it replaces nothing
    del document["resource_changes"][1]
    report = build(promotion.repo, "main", "stage", options=Options(plans={"prod.json": json.dumps(document)}))
    assert [n.code for n in report.infrastructure.notes] == ["plan-apart", "no-plan"]
    assert ("aws_sqs_queue.jobs", "change", "infra") in [
        (c.address, c.action, c.module) for c in report.infrastructure.changes
    ]


# -- rendering -------------------------------------------------------------------------------------


def test_markdown_is_safe_to_post(promotion: Sandbox) -> None:
    report = build(promotion.repo, "main", "stage", Config(ticket_url="https://t.example/{ticket}"))
    out = markdown.render(report)
    assert out.startswith(markdown.MARKER + "\n## What ships: `stage` → `main`")
    assert (
        "**3 pull requests** · 1 commit without one · **1 database migration** · **2 infrastructure changes** · **1 new setting**"
        in out
    )
    assert "> [!WARNING]" in out and "> **2 things need a look before this is promoted**" in out
    # a title cannot break the table or notify anybody
    assert "Order totals \\| with a pipe and @\u200bsomeone" in out and "@someone" not in out
    assert "[ABC-12](https://t.example/ABC-12)" in out
    assert "- **remove** `aws_s3_bucket.uploads` · #42" in out
    assert "- `PAYMENTS_KEY` · **no fallback in the code**" in out
    assert "- **Dependencies:** `requirements.txt`" in out
    assert "### Without a pull request (1)" in out and "typo fixed directly · Eve" in out
    assert out.rstrip().endswith("changed</sub>")


@pytest.mark.parametrize(
    ("raw", "safe"),
    [
        ("<script>alert(1)</script>", "&lt;script&gt;alert(1)&lt;/script&gt;"),
        ("ping @alice and @bob-2", "ping @\u200balice and @\u200bbob-2"),
        ("a | b", "a \\| b"),
        ("closes #12", "closes #\u200b12"),
        ("line\nbreak\tand   spaces", "line break and spaces"),
        ("*bold* _it_ `code` [link](x)", "\\*bold\\* \\_it\\_ \\`code\\` \\[link\\](x)"),
        ("email a@b.c stays", "email a@\u200bb.c stays"),
    ],
)
def test_text_from_commits_is_escaped(raw: str, safe: str) -> None:
    assert markdown.text(raw) == safe


def test_a_report_longer_than_a_comment_is_shortened_from_the_routine_end(promotion: Sandbox) -> None:
    report = build(promotion.repo, "main", "stage")
    base = report.pull_requests[0]
    report.pull_requests = [
        type(base)(
            number=1000 + i,
            title="A fairly long pull request title number %d" % i,
            kind="merge",
            merge_sha="a" * 40,
            author="Somebody",
            areas=["apps/orders"],
        )
        for i in range(900)
    ]
    full = markdown.render(report, limit=None)
    assert len(full) > 20_000
    for limit in (20_000, 8_000, 4_000):
        fitted = markdown.render(report, limit=limit)
        assert len(fitted) <= limit
        assert (
            "need a look before this is promoted" in fitted and "aws_s3_bucket.uploads" in fitted
        )  # what matters stays
    assert len(markdown.render(report, limit=300)) <= 300


def test_an_empty_report_says_so_in_every_format(promotion: Sandbox) -> None:
    report = build(promotion.repo, "stage", "stage")
    assert "the same commit: nothing to promote" in markdown.render(report)
    assert "nothing to promote" in plain.render(report)
    assert slack.render(report) == {"text": "What ships: stage → stage: nothing to promote."}


def test_text_and_slack(promotion: Sandbox) -> None:
    report = build(promotion.repo, "main", "stage")
    out = plain.render(report)
    assert "What ships: stage -> main" in out and "Needs a look before promoting (2)" in out
    assert "\x1b[" not in out and "\x1b[" in plain.render(report, colour=True)
    assert "    0002_totals  #41" in out and "      - Remove field order.legacy_ref" in out
    payload = slack.render(report, link="https://example.com/pr/1")
    assert payload["text"] == "What ships: stage → main: 3 pull requests, 1 migrations, 2 to look at"
    assert payload["blocks"][0]["type"] == "header" and "<https://example.com/pr/1|Full report>" in json.dumps(
        payload, ensure_ascii=False
    )


def test_json_keeps_its_shape(promotion: Sandbox) -> None:
    data = build(promotion.repo, "main", "stage").to_dict()
    assert data["schema"] == 1 and data["generated_by"] == f"whatships {__version__}"
    assert set(data) >= {
        "base",
        "head",
        "base_sha",
        "head_sha",
        "pull_requests",
        "direct_commits",
        "migrations",
        "infrastructure",
        "settings",
        "watched",
        "notes",
        "counts",
        "level",
    }
    assert set(data["pull_requests"][0]) >= {
        "number",
        "title",
        "author",
        "url",
        "labels",
        "tickets",
        "areas",
        "touches",
        "merge_sha",
    }
    assert set(data["migrations"][0]) >= {
        "path",
        "framework",
        "status",
        "app",
        "name",
        "operations",
        "signals",
        "pull_requests",
    }
    json.dumps(data)  # and all of it is plain data


# -- the command -----------------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def no_ambient_github(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITHUB_REPOSITORY",
        "GITHUB_EVENT_PATH",
        "GITHUB_ACTIONS",
        "GITHUB_STEP_SUMMARY",
        "GITHUB_OUTPUT",
        "GITHUB_REF",
        "GITHUB_API_URL",
    ):
        monkeypatch.delenv(name, raising=False)


def run(capsys: pytest.CaptureFixture[str], *args: str) -> tuple[int, str, str]:
    code = main(list(args))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_the_command_in_each_format(promotion: Sandbox, capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    repo = str(promotion.path)
    code, out, _ = run(capsys, "-C", repo, "--base", "main", "--head", "stage")
    assert code == 0 and out.startswith("What ships: stage -> main")
    code, out, _ = run(capsys, "report", "-C", repo, "--base", "main", "--head", "stage", "--format", "json")
    assert code == 0 and json.loads(out)["counts"]["pull_requests"] == 3
    code, out, _ = run(
        capsys, "-C", repo, "--base", "main", "--head", "stage", "-f", "markdown", "--title", "Going live"
    )
    assert code == 0 and out.startswith("## Going live: `stage` → `main`") and markdown.MARKER not in out
    code, out, _ = run(capsys, "-C", repo, "--base", "main", "--head", "stage", "-f", "slack")
    assert code == 0 and json.loads(out)["blocks"]
    target = tmp_path / "report.md"
    code, out, _ = run(capsys, "-C", repo, "--base", "main", "--head", "stage", "-f", "markdown", "-o", str(target))
    assert code == 0 and out == "" and target.read_text(encoding="utf-8").startswith("## What ships")


def test_defaults_come_from_the_repository(promotion: Sandbox, capsys: pytest.CaptureFixture[str]) -> None:
    promotion.checkout("stage")
    code, out, _ = run(capsys, "-C", str(promotion.path))
    assert code == 0 and out.startswith("What ships: stage -> main")  # the current branch against main
    promotion.write({".whatships.toml": 'base = "main"\nhead = "develop"\n'})
    code, out, _ = run(capsys, "-C", str(promotion.path))
    assert out.startswith("What ships: develop -> main")


def test_the_last_promotion_and_one_merge(promotion: Sandbox, capsys: pytest.CaptureFixture[str]) -> None:
    merge = promotion.pull_request(60, "stage", "Promote", into="main")
    code, out, _ = run(capsys, "-C", str(promotion.path), "--base", "main", "--last", "-f", "json")
    data = json.loads(out)
    assert code == 0 and (data["base"], data["head"], data["counts"]["pull_requests"]) == ("main", "stage", 3)
    code, out, _ = run(capsys, "-C", str(promotion.path), "--merge", merge, "-f", "json")
    assert json.loads(out)["head"] == "stage" and json.loads(out)["counts"]["migrations"] == 1
    code, _, err = run(capsys, "-C", str(promotion.path), "--merge", "develop")
    assert code == 2 and "is not a merge commit" in err


def test_failing_the_job_on_what_was_found(promotion: Sandbox, capsys: pytest.CaptureFixture[str]) -> None:
    repo = str(promotion.path)
    assert run(capsys, "-C", repo, "--base", "main", "--head", "stage", "--fail-on", "attention")[0] == 1
    assert run(capsys, "-C", repo, "--base", "main", "--head", "stage", "--fail-on", "never")[0] == 0
    assert run(capsys, "-C", repo, "--base", "stage", "--head", "stage", "--fail-on", "check")[0] == 0


def test_mistakes_are_explained_and_exit_with_2(
    promotion: Sandbox, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    repo = str(promotion.path)
    code, out, err = run(capsys, "-C", repo, "--base", "nope", "--head", "stage")
    assert (code, out) == (2, "") and "whatships: there is no commit named 'nope'" in err
    code, _, err = run(capsys, "-C", str(tmp_path))
    assert code == 2 and "not inside a git repository" in err
    code, _, err = run(
        capsys, "-C", repo, "--base", "main", "--head", "stage", "--plan", str(tmp_path / "missing.json")
    )
    assert code == 2 and "cannot read the plan" in err
    (tmp_path / "bad.json").write_text("{}", encoding="utf-8")
    code, _, err = run(capsys, "-C", repo, "--base", "main", "--head", "stage", "--plan", str(tmp_path / "bad.json"))
    assert code == 2 and "is not a Terraform plan" in err
    promotion.write({".whatships.toml": "bse = 1\n"})
    code, _, err = run(capsys, "-C", repo, "--base", "main", "--head", "stage")
    assert code == 2 and "unknown key 'bse'" in err
    assert run(capsys, "version")[1].strip() == f"whatships {__version__}"


def test_in_a_pull_request_workflow_the_event_names_the_two_sides(
    promotion: Sandbox, capsys: pytest.CaptureFixture[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    event = {
        "pull_request": {
            "number": 60,
            "base": {"ref": "main", "sha": promotion.git("rev-parse", "main")},
            "head": {"ref": "stage", "sha": promotion.git("rev-parse", "stage")},
        }
    }
    (tmp_path / "event.json").write_text(json.dumps(event), encoding="utf-8")
    summary, output = tmp_path / "summary.md", tmp_path / "output.txt"
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(tmp_path / "event.json"))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    promotion.git("checkout", "-q", "--detach", "develop")  # the checkout is something else entirely

    code, out, _ = run(capsys, "-C", str(promotion.path), "-f", "json")

    data = json.loads(out)
    assert code == 0 and (data["base"], data["head"], data["counts"]["pull_requests"]) == ("main", "stage", 3)
    assert summary.read_text(encoding="utf-8").startswith("## What ships: `stage` → `main`")
    outputs = dict(line.split("=", 1) for line in output.read_text(encoding="utf-8").splitlines())
    assert outputs["level"] == "attention" and outputs["pull-requests"] == "3" and outputs["attention"] == "2"


# -- GitHub ----------------------------------------------------------------------------------------


class FakeGitHub(BaseHTTPRequestHandler):
    """Enough of the API to check what is asked of it and what is done with the answers."""

    calls: list[tuple[str, str, Any]] = []
    comments: list[dict[str, Any]] = []
    merged_as: str | None = None  # the commit GitHub says pull request 41 was merged as

    def log_message(self, *args: Any) -> None:
        pass

    def _send(self, status: int, body: Any) -> None:
        raw = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _handle(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        FakeGitHub.calls.append((self.command, self.path, body))
        if self.headers.get("Authorization") != "Bearer good-token":
            return self._send(401, {"message": "Bad credentials"})
        if self.path == "/graphql":
            query = body["query"]
            repository: dict[str, Any] = {}
            if "p41:" in query:
                repository["p41"] = {
                    "number": 41,
                    "title": "Order totals (edited later)",
                    "url": "https://gh.example/pr/41",
                    "author": {"login": "ana"},
                    "labels": {"nodes": [{"name": "backend"}]},
                    "headRefName": "feature/ABC-12-totals",
                    "mergeCommit": {"oid": FakeGitHub.merged_as},
                }
                repository["p42"] = None  # deleted, or not visible to this token
            for index in range(5):
                if f"c{index}:" in query:
                    repository[f"c{index}"] = {
                        "associatedPullRequests": {
                            "nodes": [
                                {
                                    "number": 77,
                                    "title": "Typos",
                                    "url": "https://gh.example/pr/77",
                                    "author": {"login": "eve"},
                                    "labels": {"nodes": []},
                                    "headRefName": "typos",
                                    "merged": True,
                                }
                            ]
                        }
                    }
            return self._send(
                200,
                {
                    "data": {"repository": repository},
                    "errors": [{"message": "Could not resolve to a PullRequest", "type": "NOT_FOUND"}],
                },
            )
        if self.command == "GET" and "/issues/60/comments" in self.path:
            return self._send(200, FakeGitHub.comments)
        if self.command == "POST" and self.path.endswith("/issues/60/comments"):
            FakeGitHub.comments.append(
                {
                    "id": 9,
                    "body": body["body"],
                    "html_url": "https://gh.example/pr/60#c9",
                    "user": {"login": "github-actions[bot]", "type": "Bot"},
                }
            )
            return self._send(201, FakeGitHub.comments[-1])
        if self.command == "PATCH" and self.path.endswith("/issues/comments/9"):
            FakeGitHub.comments[0]["body"] = body["body"]
            return self._send(200, FakeGitHub.comments[0])
        return self._send(404, {"message": "Not Found"})

    do_GET = do_POST = do_PATCH = _handle


@pytest.fixture
def api() -> Iterator[str]:
    FakeGitHub.calls, FakeGitHub.comments, FakeGitHub.merged_as = [], [], None
    server = ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_github_fills_in_what_git_does_not_record(promotion: Sandbox, api: str) -> None:
    from_git = {p.number: p for p in build(promotion.repo, "main", "stage").pull_requests}
    FakeGitHub.merged_as = from_git[41].merge_sha
    report = build(
        promotion.repo, "main", "stage", options=Options(enrich=enricher(GitHub("good-token", api), "acme/app"))
    )
    by_number = {p.number: p for p in report.pull_requests}
    assert (by_number[41].title, by_number[41].author, by_number[41].labels, by_number[41].url) == (
        "Order totals (edited later)",
        "ana",
        ["backend"],
        "https://gh.example/pr/41",
    )
    assert by_number[42].title == "Rename the queue, drop the bucket"  # not found there: what git said stands
    # the commit that named no pull request came from one, by rebase
    assert (by_number[77].kind, by_number[77].author, by_number[77].commits) == ("rebase", "eve", 1)
    assert report.direct_commits == [] and "direct-commits" not in [n.code for n in report.notes]


def test_a_number_that_is_another_pull_request_on_github_is_not_believed(promotion: Sandbox, api: str) -> None:
    # "#41" in a commit message may be the number of a pull request in a fork, or in the repository
    # this one was imported from. GitHub's #41 was merged as some other commit: its title is not ours.
    FakeGitHub.merged_as = "f" * 40
    report = build(
        promotion.repo, "main", "stage", options=Options(enrich=enricher(GitHub("good-token", api), "acme/app"))
    )
    found = next(p for p in report.pull_requests if p.number == 41)
    assert found.title != "Order totals (edited later)" and found.author != "ana" and found.labels == []


def test_without_a_working_token_the_report_still_stands(promotion: Sandbox, api: str) -> None:
    report = build(
        promotion.repo, "main", "stage", options=Options(enrich=enricher(GitHub("bad-token", api), "acme/app"))
    )
    assert [p.number for p in report.pull_requests] == [43, 42, 41]
    assert [n.code for n in report.notes] == [
        "direct-commits",
        "not-enriched",
    ] and "did not accept the token" in report.notes[1].message


def test_the_comment_is_written_once_and_then_kept_up_to_date(
    promotion: Sandbox, api: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "good-token")
    monkeypatch.setenv("GITHUB_API_URL", api)
    monkeypatch.setenv("GITHUB_REPOSITORY", "acme/app")
    arguments = ["comment", "-C", str(promotion.path), "--base", "main", "--head", "stage", "--pr", "60", "--no-github"]

    code, _, err = run(capsys, *arguments)
    assert code == 0 and "comment written: https://gh.example/pr/60#c9" in err
    assert len(FakeGitHub.comments) == 1 and FakeGitHub.comments[0]["body"].startswith(markdown.MARKER)

    promotion.checkout("stage")
    promotion.commit("one more", {"late.py": "1\n"})
    code, _, _ = run(capsys, *arguments)
    assert code == 0 and len(FakeGitHub.comments) == 1  # edited in place, not added again
    assert "2 commits without one" in FakeGitHub.comments[0]["body"]
    # the second run asks who the token is before it replaces a comment: only its own, or a bot's
    assert [call[0] for call in FakeGitHub.calls] == ["GET", "POST", "GET", "GET", "PATCH"]
    assert FakeGitHub.calls[3][1] == "/user"

    code, out, _ = run(capsys, *arguments, "--dry-run")
    assert code == 0 and out.startswith(markdown.MARKER) and len(FakeGitHub.calls) == 5  # nothing sent


def test_what_the_comment_needs(
    promotion: Sandbox, api: str, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    arguments = ["comment", "-C", str(promotion.path), "--base", "main", "--head", "stage"]
    code, _, err = run(capsys, *arguments)
    assert code == 2 and "which pull request" in err
    code, _, err = run(capsys, *arguments, "--pr", "60")
    assert code == 2 and "which repository" in err
    code, _, err = run(capsys, *arguments, "--pr", "60", "--repository", "acme/app")
    assert code == 2 and "needs a token" in err
    monkeypatch.setenv("GITHUB_TOKEN", "bad-token")
    monkeypatch.setenv("GITHUB_API_URL", api)
    code, _, err = run(capsys, *arguments, "--pr", "60", "--repository", "acme/app", "--no-github")
    assert code == 2 and "did not accept the token" in err


def test_the_token_only_goes_to_the_api_over_https() -> None:
    with pytest.raises(GitHubError, match="must start with https://"):
        GitHub("t", "http://api.example.com")
    with pytest.raises(GitHubError, match="no usable token"):
        GitHub("", "https://api.github.com")
    with pytest.raises(GitHubError, match="no usable token"):
        GitHub("abc\nX-Injected: 1", "https://api.github.com")
    client = GitHub("t", "https://api.github.com")
    with pytest.raises(GitHubError, match="refusing to send the token to another host"):
        client.request("GET", "https://evil.example.com/repos/x")
    assert client.graphql_url == "https://api.github.com/graphql"
    assert GitHub("t", "https://ghe.example.com/api/v3").graphql_url == "https://ghe.example.com/api/graphql"


def test_report_type_is_plain(promotion: Sandbox) -> None:
    assert isinstance(build(promotion.repo, "main", "stage"), Report)


def test_messages_keep_their_code_spans_and_nothing_else(promotion: Sandbox) -> None:
    out = markdown.render(build(promotion.repo, "main", "stage"))
    assert "*Check:* 1 commit reached `stage` without a pull request." in out
    assert "\\`" not in out
    # a name that tries to close its code span cannot smuggle a mention or markup out of it
    assert markdown._plain("Drops `a` @bob <b>x</b> `c`") == "Drops `a` @\u200bbob &lt;b&gt;x&lt;/b&gt; `c`"
    assert markdown._plain("odd ` one @bob") == "odd \\` one @\u200bbob"
