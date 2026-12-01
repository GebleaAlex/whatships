"""Second review, what is printed. Each test failed when it was written and says what should happen instead."""

from __future__ import annotations

import json

import pytest

from whatships.cli import main
from whatships.migrations import sql

from .conftest import Sandbox


def test_json_output_carries_no_bidi_or_invisible_characters(flow: Sandbox, capsys: pytest.CaptureFixture[str]) -> None:
    # SECURITY.md: "Control, bidi and invisible characters are taken out of everything that is
    # printed, so a commit subject cannot clear a terminal, reorder a line or hide text."
    # Today that holds for text, Markdown and Slack. `--format json` prints the report as it was
    # read: json.dumps escapes the C0 controls, and nothing else. A right-to-left override, a
    # zero-width space and a C1 control (0x9b, which terminals read as the start of an escape
    # sequence) reach the terminal from a commit subject.
    # Should: the JSON is made from the scrubbed report, like the text.
    flow.commit("tidy \u202e up \u200b now \x9b2J", {"a.py": "1\n"})
    flow.checkout("stage")
    flow.git("merge", "-q", "develop")
    assert main(["-C", str(flow.path), "--base", "main", "--head", "stage", "--format", "json", "--no-github"]) == 0
    printed = capsys.readouterr().out
    assert json.loads(printed)["direct_commits"][0]["subject"].startswith("tidy")
    assert not [hex(ord(char)) for char in printed if char in "\u202e\u200b\x9b"]


def test_a_password_written_in_sql_is_not_quoted_in_the_report() -> None:
    # SECURITY.md: "SQL in a migration is summarised by what it does, not quoted, but a statement
    # it does not recognise is shown shortened". Recognised or not, CREATE ROLE, ALTER ROLE,
    # INSERT, GRANT and the rest of the "for the record" statements are printed as written, the
    # first hundred characters of them, string literals included: a role's password goes into
    # the comment on the pull request.
    # Should: what is quoted is quoted with its literals blanked (the reader already has the
    # statement in that form, to match keywords on).
    secret = "hunter2-hunter2"
    for statement in (
        f"CREATE ROLE reporting LOGIN PASSWORD '{secret}';",
        f"ALTER USER app WITH PASSWORD '{secret}';",
        f"INSERT INTO api_keys (owner, key) VALUES ('ci', '{secret}');",
    ):
        summaries = [operation.summary for operation in sql.describe(statement)]
        assert summaries and secret not in " ".join(summaries), summaries
