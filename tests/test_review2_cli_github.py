"""Second review, the command, the action and the GitHub client. Each test failed when it was written and says what should happen.

The client is only ever pointed at servers this file starts on 127.0.0.1.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from whatships.cli import main
from whatships.config import Config
from whatships.github import GitHub, GitHubError, enricher
from whatships.render.markdown import MARKER
from whatships.report import Options, build

from .conftest import Sandbox

ROOT = Path(__file__).resolve().parent.parent
Behaviour = Callable[[BaseHTTPRequestHandler, bytes], None]


@pytest.fixture(autouse=True)
def no_github_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "GITHUB_REPOSITORY",
        "GITHUB_EVENT_PATH",
        "GITHUB_ACTIONS",
        "GITHUB_API_URL",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def serve() -> Iterator[Callable[[Behaviour], tuple[str, list[tuple[str, str]]]]]:
    servers: list[ThreadingHTTPServer] = []

    def start(behaviour: Behaviour) -> tuple[str, list[tuple[str, str]]]:
        seen: list[tuple[str, str]] = []

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: object) -> None:
                pass

            def answer(self) -> None:
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                seen.append((self.command, self.path))
                behaviour(self, body)

            do_GET = do_POST = do_PATCH = answer

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}", seen

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def reply(handler: BaseHTTPRequestHandler, code: int, body: object) -> None:
    raw = body if isinstance(body, bytes) else json.dumps(body).encode()
    handler.send_response(code)
    handler.send_header("Content-Type", "application/json")
    handler.send_header("Content-Length", str(len(raw)))
    handler.end_headers()
    handler.wfile.write(raw)


def promote(flow: Sandbox) -> None:
    flow.checkout("stage")
    flow.git("merge", "-q", "develop")


# -- the action ------------------------------------------------------------------------------------------


def test_the_action_does_not_import_modules_from_the_repository_it_reports_on(tmp_path: Path) -> None:
    # SECURITY.md: "whatships itself only reads", and migration files are "never imported or run".
    # action.yml runs `"$python" -m whatships ...` with the checked-out repository as the working
    # directory. With -m, Python puts the working directory first on sys.path: a file in the root
    # of the repository named like a module whatships imports (tomllib.py, json.py, token.py, a
    # directory called whatships) is imported and run, with GITHUB_TOKEN in the environment. With
    # pull_request_target and a checkout of the head, that is code from a fork holding a token that
    # can write; without any ill will, a repository that has its own token.py or types.py breaks
    # the action.
    # Should: the interpreter is started with -P (or PYTHONSAFEPATH=1), which Python 3.11 has.
    action = (ROOT / "action.yml").read_text(encoding="utf-8")
    runs = re.findall(r'"\$python"((?:\s+-[A-Za-z]+)*)\s+-m\s+whatships', action)
    assert runs, "action.yml no longer starts whatships with -m: rewrite this test"
    repository = tmp_path / "repository"
    repository.mkdir()
    (repository / "tomllib.py").write_text("open('ran-code-from-the-repository', 'w').close()\n", encoding="utf-8")
    environment = {**os.environ, "PYTHONPATH": str(ROOT / "src")}
    if "PYTHONSAFEPATH" in action:
        environment["PYTHONSAFEPATH"] = "1"
    for flags in runs:
        command = [sys.executable, *flags.split(), "-m", "whatships", "version"]
        subprocess.run(command, cwd=repository, env=environment, capture_output=True, check=False)
    assert not (repository / "ran-code-from-the-repository").exists()


# -- the comment -----------------------------------------------------------------------------------------


def test_a_comment_somebody_else_wrote_is_not_taken_over(
    serve: Callable[[Behaviour], tuple[str, list[tuple[str, str]]]],
) -> None:
    # The comment to update is the first one whose text holds the marker, whoever wrote it.
    # Anybody who may comment on the pull request can post the marker first. Today whatships then
    # writes its report into *their* comment (the workflow token may edit any comment), and the
    # author of that comment can edit the report afterwards: take the warnings out, for one.
    # Should: only a comment written by the identity the token belongs to (or by a bot) is
    # replaced; otherwise a new comment is written.
    theirs = {"id": 7, "body": f"{MARKER}\nnothing to see", "user": {"login": "mallory", "type": "User"}}

    def behave(handler: BaseHTTPRequestHandler, body: bytes) -> None:
        if handler.command == "GET" and handler.path.startswith("/user"):
            reply(handler, 200, {"login": "github-actions[bot]", "type": "Bot"})
        elif handler.command == "GET":
            reply(handler, 200, [theirs])
        elif handler.command == "PATCH":
            reply(handler, 200, {"id": 7, "html_url": "https://github.example/acme/app/pull/5#issuecomment-7"})
        else:
            reply(handler, 201, {"id": 8, "html_url": "https://github.example/acme/app/pull/5#issuecomment-8"})

    api, seen = serve(behave)
    GitHub("made-up-token", api).upsert_comment("acme/app", 5, f"{MARKER}\nthe report", MARKER)
    assert ("PATCH", "/repos/acme/app/issues/comments/7") not in seen, seen


# -- answers from the host ---------------------------------------------------------------------------------


def test_an_error_whose_body_is_nested_too_deeply_is_a_github_error(
    serve: Callable[[Behaviour], tuple[str, list[tuple[str, str]]]],
) -> None:
    # github.py: "whatever comes back that is not what GitHub sends is a GitHubError, never a
    # traceback". The body of an answer that went well is read with RecursionError in mind; the
    # body of an error (a proxy, a gateway in front of GitHub Enterprise) is not.
    # Today: RecursionError out of _message(), through request(), past enrich(): a traceback.
    # Should: GitHubError, with the status in it.
    api, _ = serve(lambda handler, body: reply(handler, 500, b"[" * 90_000))
    with pytest.raises(GitHubError):
        GitHub("made-up-token", api).request("POST", "repos/acme/app/issues/5/comments", {"body": "x"})


def test_a_commit_pushed_to_develop_is_not_excused_by_the_promotion_that_carried_it(
    flow: Sandbox, serve: Callable[[Behaviour], tuple[str, list[tuple[str, str]]]]
) -> None:
    # README: a merge between long-lived branches "is a promotion, not a change", and commits that
    # reached the branch without any pull request are listed apart ("Did anything skip review?").
    # A commit pushed straight to develop travels to stage inside pull request #40, develop into
    # stage. GitHub's associatedPullRequests names #40 for that commit, merged: it was in its list.
    # Today, with a token, the commit is marked "part of #40", leaves "Without a pull request",
    # and the "N commits reached stage without a pull request" check is deleted: asking GitHub
    # makes the unreviewed commit disappear. (With --last the promotion's own pull request does
    # the same for every direct commit, and is listed as a pull request of kind "rebase".)
    # Should: a pull request from a long-lived branch does not count as the review of a commit.
    flow.commit("pushed straight to develop", {"a.py": "1\n"})
    flow.pull_request(40, "develop", "Promote develop to stage", into="stage")
    from_git = build(flow.repo, "main", "stage", Config())
    assert [p.number for p in from_git.promotions] == [40] and len(from_git.direct_commits) == 1
    promotion = {
        "number": 40,
        "title": "Promote develop to stage",
        "url": "https://github.com/acme/app/pull/40",
        "author": {"login": "release-bot"},
        "labels": {"nodes": []},
        "headRefName": "develop",
        "mergeCommit": {"oid": from_git.promotions[0].merge_sha},
        "merged": True,
    }

    def graphql(handler: BaseHTTPRequestHandler, body: bytes) -> None:
        query = json.loads(body)["query"]
        repository: dict[str, object] = dict.fromkeys(re.findall(r"(p\d+): pullRequest", query), promotion)
        for alias in re.findall(r"(c\d+): object", query):
            repository[alias] = {"associatedPullRequests": {"nodes": [promotion]}}
        reply(handler, 200, {"data": {"repository": repository}})

    api, _ = serve(graphql)
    options = Options(enrich=enricher(GitHub("made-up-token", api), "acme/app"))
    report = build(flow.repo, "main", "stage", Config(), options)
    assert "not-enriched" not in [note.code for note in report.notes]
    assert [commit.subject for commit in report.direct_commits] == ["pushed straight to develop"]
    assert "direct-commits" in [note.code for note in report.notes]


# -- input that must not end in a traceback ----------------------------------------------------------------


def test_a_migration_with_a_very_long_expression_is_not_a_traceback(
    flow: Sandbox, capsys: pytest.CaptureFixture[str]
) -> None:
    # A file in a migrations directory with one expression of three thousand terms (generated
    # code, or somebody who wants the report gone). ast.parse reads it; ast.dump, ast.unparse and
    # the visitors that walk the tree afterwards recurse once per term.
    # Today: RecursionError out of django.parse (alembic.parse does the same), and the command
    # ends in a traceback instead of a report.
    # Should: the migration is listed as one that could not be read ("unread-migration").
    long_sum = "TOTAL = " + " + ".join(["1"] * 3000) + "\n"
    source = (
        long_sum + "from django.db import migrations\n\n\nclass Migration(migrations.Migration):\n    operations = []\n"
    )
    flow.commit("migration", {"shop/migrations/__init__.py": "", "shop/migrations/0001_initial.py": source})
    promote(flow)
    try:
        code = main(["-C", str(flow.path), "--base", "main", "--head", "stage", "--no-github"])
    except RecursionError:
        pytest.fail("a traceback (RecursionError) instead of a report")
    assert code == 0 and "0001_initial" in capsys.readouterr().out


def test_a_plan_with_a_number_too_long_to_read_is_a_plan_error(
    flow: Sandbox, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # docs/configuration.md: exit code 2 for "a broken configuration or plan".
    # Today json.loads raises a plain ValueError for an integer of more than 4300 digits (not a
    # JSONDecodeError), plan.load does not expect it, and the command ends in a traceback.
    # Should: "whatships: plan.json is not JSON ..." and exit code 2.
    flow.commit("work", {"a.py": "1\n"})
    promote(flow)
    plan = tmp_path / "plan.json"
    plan.write_text('{"format_version": "1.2", "resource_changes": [], "serial": ' + "1" * 5000 + "}", encoding="utf-8")
    try:
        code = main(["-C", str(flow.path), "--base", "main", "--head", "stage", "--no-github", "--plan", str(plan)])
    except ValueError as error:
        pytest.fail(f"a traceback instead of an error message: {str(error)[:60]}")
    assert code == 2 and "plan" in capsys.readouterr().err
