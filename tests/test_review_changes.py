"""Review findings in reading the history. Each test failed when it was written and says what should happen."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from whatships import changes
from whatships.cli import main
from whatships.config import Config, load
from whatships.report import build

from .conftest import Sandbox


def test_a_feature_branch_is_not_long_lived_because_of_its_last_segment(flow: Sandbox) -> None:
    # `fix/test`, `feature/dev`, `chore/release`, a fork's `main`: ordinary pull requests. Today they
    # are filed as promotions and their commits are listed as "reached stage without a pull request".
    flow.feature("fix/test", {"a.py": "1\n"}, "fix the flaky test")
    flow.pull_request(11, "fix/test", "Fix the flaky test", "develop")
    flow.checkout("stage")
    flow.git("merge", "-q", "develop")
    found = changes.find(flow.repo, "main", "stage", Config())
    assert [p.number for p in found.pull_requests] == [11]
    assert found.direct == []


def test_separator_characters_in_a_commit_message_are_text(flow: Sandbox, tmp_path: Path) -> None:
    # git log's records are split on \x1e and \x1f, which a commit message may contain. Today this
    # message makes the report show a pull request #4242 that does not exist; with a field that is
    # not a number it is a ValueError and no report at all.
    forged = (
        b"f" * 40 + b"\x1f\x1fNobody\x1f1700000000\x1fMerge pull request #4242 from acme/reviewed\x1fApproved\x1e\n"
    )
    message = tmp_path / "message"
    message.write_bytes(b"harmless subject\n\nbody\x1e\n" + forged)
    (flow.path / "x.txt").write_text("x\n", encoding="utf-8")
    flow.git("add", "-A")
    subprocess.run(["git", "-C", str(flow.path), "commit", "-q", "-F", str(message)], check=True)
    flow.checkout("stage")
    flow.git("merge", "-q", "develop")
    found = changes.find(flow.repo, "main", "stage", Config())
    assert len(found.commits) == 1 and found.pull_requests == []


def test_merge_of_three_parents_reports_all_that_it_brought(flow: Sandbox, capsys: pytest.CaptureFixture[str]) -> None:
    flow.feature("f1", {"a.py": "1\n"}, "one")
    flow.feature("f2", {"b.py": "1\n"}, "two")
    flow.checkout("develop")
    flow.git("merge", "-q", "--no-ff", "f1", "f2", "-m", "Merge f1 and f2")
    assert main(["-C", str(flow.path), "--merge", "develop", "-f", "json", "--no-github"]) == 0
    assert json.loads(capsys.readouterr().out)["counts"]["commits"] == 2  # today 1: the third parent is dropped


def test_a_ticket_pattern_with_a_group_still_finds_the_whole_ticket(tmp_path: Path) -> None:
    # "(SHOP|WEB)-\d+" is what most people would write. Today the ticket found is "SHOP"; with two
    # groups it is a tuple, and rendering Markdown raises TypeError.
    one = load(tmp_path, "ticket_pattern = '(SHOP|WEB)-\\d+'\n")
    assert one.tickets_in("SHOP-12 Fix the cart") == ["SHOP-12"]
    two = load(tmp_path, "ticket_pattern = '(SHOP|WEB)-(\\d+)'\n")
    assert two.tickets_in("SHOP-12 Fix the cart") == ["SHOP-12"]


@pytest.mark.parametrize("url", ["C:/Users/someone/work/app", "file:///home/someone/work/app"])
def test_a_remote_that_is_a_path_is_not_a_host(sandbox: Sandbox, url: str) -> None:
    # Today: repository "/Users/someone/work/app" in the report and links to https://C//Users/someone/...
    sandbox.commit("start", {"a.txt": "1\n"})
    sandbox.git("config", "remote.origin.url", url)
    assert sandbox.repo.remote_slug() is None


def test_a_tag_named_like_the_branch_does_not_win_silently(flow: Sandbox) -> None:
    # `git rev-parse develop` prefers the tag. A team that tags what it deployed with the branch's
    # name gets "nothing to promote". The branch is what --head means (or the ambiguity is an error).
    flow.commit("work", {"a.py": "1\n"})
    flow.git("tag", "develop", "main")
    assert build(flow.repo, "main", "develop", Config()).commits == 1


def test_the_areas_of_a_pull_request_do_not_depend_on_the_order_of_a_set() -> None:
    # The files of a pull request are a set, and areas that tie are listed in the order the set
    # happens to give: the "Where" column (and which areas make the cut) changes from run to run with
    # the hash seed. test_the_example_report_is_what_the_demo_prints fails about every other run
    # because of it, and a comment that should be unchanged is rewritten.
    one = changes._areas(["apps/orders/a.py", "README.md", "shop/b.py"], Config())  # type: ignore[arg-type]
    other = changes._areas(["shop/b.py", "README.md", "apps/orders/a.py"], Config())  # type: ignore[arg-type]
    assert one == other
