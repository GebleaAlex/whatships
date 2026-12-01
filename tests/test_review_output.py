"""Review findings in what is written out. Each test failed when it was written and says what should happen."""

from __future__ import annotations

import re

from whatships.model import DirectCommit, PullRequest, Report, Signal
from whatships.render import markdown, slack, text


def report(**fields: object) -> Report:
    made = Report("main", "stage", "a" * 40, "b" * 40, "a" * 40, commits=1, generated_by="whatships test")
    for name, value in fields.items():
        setattr(made, name, value)
    return made


def test_a_label_with_a_pipe_does_not_add_a_column() -> None:
    # In a GitHub table a pipe splits the cell even inside a code span: it has to be escaped there too.
    pull_request = PullRequest(1, "Title", "merge", "c" * 40, author="someone", labels=["area|api"])
    out = markdown.render(report(pull_requests=[pull_request]))
    row = next(line for line in out.splitlines() if line.startswith("| #1"))
    assert len(re.split(r"(?<!\\)\|", row)) - 2 == 5


def test_the_report_with_nothing_to_promote_is_escaped_like_any_other() -> None:
    # The note of an empty report is written out as it is, and it holds the branch names. A branch
    # may be called x`@octocat`<b>y (git allows it): that is a mention and raw HTML in the comment.
    empty = report(commits=0, head="x`@octocat`<b>y")
    empty.notes = [
        Signal("info", "nothing-to-ship", "`main` already has everything on `x`@octocat`<b>y`: nothing to promote.")
    ]
    out = markdown.render(empty)
    assert "<b>" not in out
    assert not re.search(r"(?<!\w)@octocat", re.sub(r"`[^`\n]*`", "", out))


def test_a_url_in_a_title_does_not_become_a_link() -> None:
    # SECURITY.md: "a pull request title cannot mention a person, open a link, or break the layout".
    # GitHub links a bare https://… and a bare www.… by itself.
    out = markdown.text("fix login, see https://example.invalid/phish and www.example.invalid")
    assert "https://example.invalid" not in out and "www.example.invalid" not in out


def test_control_characters_do_not_reach_the_terminal_or_the_comment() -> None:
    # A commit subject may hold ESC sequences (clear the screen, set the title) and bidi overrides.
    commit = DirectCommit("d" * 40, "\x1b[2J\x1b]0;title\x07 looks fine \u202egnp.exe", "Eve\x1b[1m")
    made = report(direct_commits=[commit])
    for out in (text.render(made), markdown.render(made)):
        assert "\x1b" not in out and "\x07" not in out and "\u202e" not in out


def test_slack_text_does_not_carry_a_channel_mention_from_a_branch_name() -> None:
    # The top-level "text" of a Slack message is mrkdwn: <!channel> in it notifies the channel.
    payload = slack.render(report(commits=0, head="<!channel>"))
    assert "<!channel>" not in payload["text"]
