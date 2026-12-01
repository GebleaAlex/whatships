"""What the second review led to beyond its own tests: one test for each behaviour that was added."""

from __future__ import annotations

import json
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from whatships.cli import main
from whatships.config import Config
from whatships.github import GitHub
from whatships.gitrepo import Repo
from whatships.migrations import sql
from whatships.model import DirectCommit, Migration, Report
from whatships.render import markdown, text
from whatships.render.safe import escaped
from whatships.report import Options, build, last_promotion

from .conftest import Sandbox

DATABASE = 'resource "aws_db_instance" "%s" {\n  engine = "postgres"\n%s}\n'


def codes(operations: list) -> list[str]:
    return [signal.code for operation in operations for signal in operation.signals]


def summaries(operations: list) -> list[str]:
    return [operation.summary for operation in operations]


def promote(flow: Sandbox) -> None:
    flow.checkout("stage")
    flow.git("merge", "-q", "develop")


# -- SQL ---------------------------------------------------------------------------------------------


def test_one_statement_that_does_several_things_names_each() -> None:
    assert summaries(sql.describe("RENAME TABLE a TO b, c TO d;")) == [
        "Rename table `a` to `b`",
        "Rename table `c` to `d`",
    ]
    assert summaries(sql.describe("ALTER TABLE t DROP COLUMN a, b;")) == ["Drop column `t.a`", "Drop column `t.b`"]
    assert summaries(sql.describe("ALTER TABLE t DROP (a, b);")) == ["Drop column `t.a`", "Drop column `t.b`"]
    assert codes(sql.describe("ALTER TABLE a RENAME b;")) == ["renames-table"]
    assert codes(sql.describe("ALTER TABLE a SET SCHEMA archive;")) == ["renames-table"]


def test_a_cascade_is_pointed_out() -> None:
    assert codes(sql.describe("DROP TYPE status CASCADE;")) == ["drops-dependents"]
    assert codes(sql.describe("DROP OWNED BY reporting;")) == ["drops-dependents"]
    assert codes(sql.describe("DROP TYPE status;")) == []


def test_what_mysql_runs_from_inside_a_comment_is_read() -> None:
    assert codes(sql.describe("/*!50001 DROP TABLE legacy */;\n/* DROP TABLE kept */\n")) == ["drops-table"]


def test_a_body_is_kept_whole_under_another_delimiter_and_in_a_batch() -> None:
    mysql = "DELIMITER //\nCREATE TRIGGER t BEFORE INSERT ON a FOR EACH ROW\nBEGIN\n  DELETE FROM b;\nEND//\nDELIMITER ;\nDROP TABLE c;\n"
    assert codes(sql.describe(mysql)) == ["drops-table"]
    tsql = "CREATE PROCEDURE p AS\n  DELETE FROM a;\n  TRUNCATE TABLE b;\nGO\nDROP TABLE c\nGO\n"
    assert codes(sql.describe(tsql)) == ["drops-table"]
    # a transaction opened inside a body is not a block that needs an END
    nested = "CREATE PROCEDURE p()\nBEGIN\n  BEGIN TRANSACTION;\n  COMMIT;\nEND;\nDROP TABLE c;\n"
    assert codes(sql.describe(nested)) == ["drops-table"]


def test_a_statement_that_is_quoted_is_quoted_without_what_its_strings_hold() -> None:
    (operation,) = sql.describe('GRANT ALL ON t TO app IDENTIFIED BY "hunter2";')
    assert "hunter2" not in operation.summary and operation.summary.startswith("GRANT ALL ON t TO app")


# -- the range ---------------------------------------------------------------------------------------


def test_the_last_promotion_is_not_the_hotfix_merged_after_it(flow: Sandbox) -> None:
    flow.feature("feature/one", {"a.py": "1\n"})
    flow.pull_request(1, "feature/one", "One", into="develop")
    promote(flow)
    flow.checkout("main")
    promotion = flow.merge("stage", "Merge pull request #9 from acme/stage", "Promote")
    flow.feature("hotfix-1", {"h.py": "1\n"}, start="main")
    hotfix = flow.pull_request(10, "hotfix-1", "Hotfix", into="main")
    assert last_promotion(flow.repo, "main", Config()) == promotion != hotfix
    # with no merge that names a long-lived branch, the newest merge is what there is
    assert last_promotion(flow.repo, "main", Config(long_lived=("nothing",))) == hotfix


def test_one_end_of_a_range_is_an_error_that_says_so(flow: Sandbox, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["-C", str(flow.path), "--base", "..stage", "--no-github"]) == 2
    assert "give both" in capsys.readouterr().err


def test_a_shallow_clone_that_still_reaches_the_base_is_said_to_be_shallow(flow: Sandbox, tmp_path: Path) -> None:
    for number in range(4):
        flow.commit(f"work {number}", {f"f{number}.py": "1\n"})
    promote(flow)
    flow.checkout("main")
    flow.git("merge", "-q", "develop~2")  # main is two commits behind stage
    clone = tmp_path / "clone"
    source = flow.path.as_uri()
    subprocess.run(["git", "clone", "-q", "--depth", "3", "--no-single-branch", source, str(clone)], check=True)
    report = build(Repo(clone), "main", "stage", Config())
    assert "shallow" in [note.code for note in report.notes] and report.commits == 2


def test_a_remote_keeps_the_port_its_pages_are_served_on(sandbox: Sandbox) -> None:
    sandbox.commit("start", {"a.txt": "1\n"})
    sandbox.git("config", "remote.origin.url", "https://git.example.com:8443/acme/app.git")
    assert sandbox.repo.remote_slug() == ("git.example.com:8443", "acme/app")
    sandbox.git("config", "remote.origin.url", "ssh://git@git.example.com:2222/acme/app.git")
    assert sandbox.repo.remote_slug() == ("git.example.com", "acme/app")


# -- plans -------------------------------------------------------------------------------------------


def test_a_plan_placed_by_hand_still_has_to_account_for_what_the_files_remove(flow: Sandbox) -> None:
    flow.commit("base", {"envs/prod/main.tf": DATABASE % ("main", "") + DATABASE % ("old", "")})
    for branch in ("stage", "main"):
        flow.checkout(branch)
        flow.git("merge", "-q", "develop")
    flow.checkout("develop")
    flow.commit("drop old", {"envs/prod/main.tf": DATABASE % ("main", '  instance_class = "db.r6g.large"\n')})
    promote(flow)

    def plan(*changes: dict[str, Any]) -> Options:
        document = json.dumps({"format_version": "1.2", "resource_changes": list(changes)})
        return Options(plans={"envs/prod": document}, plan_directories={"envs/prod": "envs/prod"})

    grow = {"address": "aws_db_instance.main", "type": "aws_db_instance", "change": {"actions": ["update"]}}
    drop = {"address": "aws_db_instance.old", "type": "aws_db_instance", "change": {"actions": ["delete"]}}

    whole = build(flow.repo, "main", "stage", Config(), plan(grow, drop)).infrastructure
    assert sorted((c.address, c.action) for c in whole.changes) == [
        ("aws_db_instance.main", "change"),
        ("aws_db_instance.old", "remove"),
    ]
    assert whole.notes == [] and {c.module for c in whole.changes} == {"envs/prod"}

    stale = build(flow.repo, "main", "stage", Config(), plan(grow)).infrastructure  # made before the removal
    assert [n.code for n in stale.notes] == ["plan-mismatch"] and "aws_db_instance.old" in stale.notes[0].message
    assert ("aws_db_instance.old", "remove") in [(c.address, c.action) for c in stale.changes]


# -- the comment -------------------------------------------------------------------------------------


@pytest.fixture
def github() -> Iterator[tuple[str, list[tuple[str, str]]]]:
    seen: list[tuple[str, str]] = []
    comments = [
        {"id": 3, "body": "<!-- m --> pasted by somebody", "user": {"login": "mallory", "type": "User"}},
        {"id": 4, "body": "<!-- m --> the last report", "user": {"login": "alex", "type": "User"}},
    ]

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args: object) -> None:
            pass

        def answer(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            seen.append((self.command, self.path))
            body: object = {"id": 4, "html_url": "https://github.example/c4"}
            if self.command == "GET":
                body = {"login": "alex", "type": "User"} if self.path == "/user" else comments
            raw = json.dumps(body).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        do_GET = do_POST = do_PATCH = answer

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}", seen
    server.shutdown()
    server.server_close()


def test_with_a_personal_token_the_comment_replaced_is_ones_own(github: tuple[str, list[tuple[str, str]]]) -> None:
    api, seen = github
    assert GitHub("made-up-token", api).upsert_comment("acme/app", 5, "<!-- m --> new", "<!-- m -->").endswith("c4")
    assert ("PATCH", "/repos/acme/app/issues/comments/4") in seen
    assert ("PATCH", "/repos/acme/app/issues/comments/3") not in seen


# -- what is written out -----------------------------------------------------------------------------


def test_json_keeps_the_characters_as_data_and_prints_none_of_them() -> None:
    document = json.dumps({"subject": "a\u202eb\u200bc\U000e0041d\x9be"}, ensure_ascii=False)
    printed = escaped(document)
    assert all(ord(char) < 127 for char in printed)
    assert json.loads(printed) == json.loads(document)


def test_a_title_is_not_set_as_mathematics() -> None:
    assert "$" not in markdown.text("cost is $x^2$ now").replace("\\$", "")


def test_no_line_of_the_text_report_is_a_command_to_the_runner() -> None:
    report = Report("main", "stage", "a" * 40, "b" * 40, "a" * 40, commits=1, generated_by="test")
    report.direct_commits = [DirectCommit("d" * 40, "subject", "author")]
    report.migrations = [Migration("x/001.sql", "sql", "added", app="::error::boom", name="::add-mask::x")]
    out = text.render(report)
    assert not [line for line in out.splitlines() if line.strip().startswith("::")]
