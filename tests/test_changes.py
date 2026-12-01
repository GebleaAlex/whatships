"""Which pull requests a range carries, on histories shaped like the ones teams really have."""

from __future__ import annotations

import pytest

from whatships import changes
from whatships.config import Config
from whatships.model import Commit

from .conftest import Sandbox


def numbers(found: changes.Changes) -> list[int]:
    return sorted(pr.number for pr in found.pull_requests)


def promote(flow: Sandbox, number: int = 100) -> None:
    """develop into stage, by pull request."""
    flow.pull_request(number, "develop", "Promote develop", into="stage")


def test_feature_branches_merged_through_develop_and_stage(flow: Sandbox) -> None:
    flow.feature("feature/login", {"apps/auth/login.py": "x = 1\n"}, author="Ana")
    flow.pull_request(1, "feature/login", "Add login", into="develop")
    flow.feature(
        "feature/billing", {"apps/billing/invoice.py": "y = 2\n", "apps/billing/tax.py": "z = 3\n"}, author="Dan"
    )
    flow.pull_request(2, "feature/billing", "Invoices with tax", into="develop")
    promote(flow)

    found = changes.find(flow.repo, "main", "stage", Config())

    assert numbers(found) == [1, 2]
    by_number = {pr.number: pr for pr in found.pull_requests}
    assert by_number[1].title == "Add login" and by_number[1].author == "Ana" and by_number[1].branch == "feature/login"
    assert by_number[2].files == 2 and by_number[2].areas == ["apps/billing"] and by_number[2].commits == 1
    # the pull request that moved develop into stage is context, not a change
    assert [p.number for p in found.promotions] == [100]
    assert found.direct == []
    assert found.provider == "github"


def test_a_commit_pushed_straight_to_a_long_lived_branch_is_named(flow: Sandbox) -> None:
    flow.feature("feature/a", {"a.py": "1\n"})
    flow.pull_request(1, "feature/a", "A", into="develop")
    flow.checkout("develop")
    direct = flow.commit("hotfix typed on develop", {"apps/core/fix.py": "1\n"}, author="Eve")
    promote(flow)

    found = changes.find(flow.repo, "main", "stage", Config())

    assert numbers(found) == [1]
    assert [(c.sha, c.subject, c.author, c.areas) for c in found.direct] == [
        (direct, "hotfix typed on develop", "Eve", ["apps/core"])
    ]


def test_the_commit_a_branch_started_from_is_not_counted_as_part_of_its_pull_request(flow: Sandbox) -> None:
    # develop gets a direct commit; the feature branch starts after it. The pull request brought
    # only its own commit, whatever its branch can reach.
    flow.checkout("develop")
    flow.commit("direct", {"d.py": "1\n"})
    flow.feature("feature/after", {"f.py": "1\n"})
    flow.pull_request(7, "feature/after", "After", into="develop")
    promote(flow)

    found = changes.find(flow.repo, "main", "stage", Config())

    assert found.pull_requests[0].commits == 1 and found.files_of[7] == {"f.py"}
    assert [c.subject for c in found.direct] == ["direct"]


def test_squash_merges(flow: Sandbox) -> None:
    flow.feature("feature/s", {"s.py": "1\n"}, start="stage")
    flow.squash(12, "feature/s", "Squashed change", into="stage")

    found = changes.find(flow.repo, "main", "stage", Config())

    assert [(p.number, p.title, p.kind, p.commits, p.files) for p in found.pull_requests] == [
        (12, "Squashed change", "squash", 1, 1)
    ]
    assert found.direct == []


def test_a_pull_request_merged_into_another_is_shown_inside_it(flow: Sandbox) -> None:
    flow.feature("feature/big", {"big.py": "1\n"})
    flow.feature("feature/part", {"part.py": "1\n"}, start="feature/big")
    flow.pull_request(1, "feature/part", "A part", into="feature/big")
    flow.pull_request(2, "feature/big", "The whole", into="develop")
    promote(flow)

    found = changes.find(flow.repo, "main", "stage", Config())

    by_number = {pr.number: pr for pr in found.pull_requests}
    assert by_number[1].inside == 2 and by_number[2].inside is None
    assert found.files_of[1] == {"part.py"}
    # the outer one carries everything merged into it; a commit is owned by the innermost
    assert found.files_of[2] == {"big.py", "part.py"} and by_number[2].commits == 2
    assert found.owner_of[flow.git("rev-parse", "feature/part")] == 1


def test_a_pull_request_reverted_in_the_same_promotion(flow: Sandbox) -> None:
    flow.feature("feature/x", {"x.py": "1\n"})
    flow.pull_request(1, "feature/x", "Risky thing", into="develop")
    flow.feature("revert-1-feature/x", {"x.py": None}, message='Revert "Risky thing"')
    flow.pull_request(2, "revert-1-feature/x", 'Revert "Risky thing"', into="develop")
    promote(flow)

    found = changes.find(flow.repo, "main", "stage", Config())

    by_number = {pr.number: pr for pr in found.pull_requests}
    assert by_number[1].reverted_by == 2 and by_number[2].reverts == 1


def test_tickets_are_read_from_branch_and_title(flow: Sandbox) -> None:
    flow.feature("ABC-12-login", {"a.py": "1\n"})
    flow.pull_request(1, "ABC-12-login", "Login [XY-7]", into="develop")
    promote(flow)

    found = changes.find(flow.repo, "main", "stage", Config())

    assert found.pull_requests[0].tickets == ["ABC-12", "XY-7"]


def test_merging_production_back_is_not_a_change(flow: Sandbox) -> None:
    flow.checkout("main")
    flow.commit("hotfix on production", {"hot.py": "1\n"})
    flow.feature("feature/a", {"a.py": "1\n"})
    flow.pull_request(1, "feature/a", "A", into="develop")
    promote(flow)
    flow.pull_request(101, "main", "Bring the hotfix back", into="stage")

    found = changes.find(flow.repo, "main", "stage", Config())

    assert numbers(found) == [1]
    assert sorted(p.number for p in found.promotions) == [100, 101]
    assert found.direct == []  # the hotfix is on main already: it does not ship again


def test_a_range_longer_than_the_limit_is_read_from_its_newest_end(flow: Sandbox) -> None:
    flow.feature("feature/a", {"a.py": "1\n"})
    flow.commit("more", {"a2.py": "1\n"})
    flow.pull_request(1, "feature/a", "A", into="develop")
    flow.checkout("develop")
    flow.commit("direct", {"d.py": "1\n"})
    flow.feature("feature/b", {"b.py": "1\n"})
    flow.pull_request(2, "feature/b", "B", into="develop")
    promote(flow)

    found = changes.find(flow.repo, "main", "stage", Config())
    assert [(p.number, p.commits, p.files, p.inside) for p in found.pull_requests] == [(2, 1, 1, None), (1, 2, 2, None)]
    assert not found.truncated and len(found.commits) == 7

    # the newest commits are the ones kept: the promotion merge, the merge of #2 and its one commit
    newest = changes.find(flow.repo, "main", "stage", Config(), limit=3)
    assert newest.truncated and len(newest.commits) == 3
    assert [(p.number, p.commits) for p in newest.pull_requests] == [(2, 1)]
    assert changes.find(flow.repo, "main", "stage", Config(), limit=10**9).truncated is False  # capped, not refused


@pytest.mark.parametrize(
    ("subject", "body", "parents", "expected"),
    [
        (
            "Merge pull request #12 from acme/feature/x",
            "The title",
            2,
            (12, "The title", "merge", "github", "feature/x"),
        ),
        ("Merge pull request #12 from acme/fix", "", 2, (12, "fix", "merge", "github", "fix")),
        ("Fix the thing (#34)", "", 1, (34, "Fix the thing", "squash", "github", None)),
        ("Cherry-pick (#3) (#99)", "", 1, (99, "Cherry-pick (#3)", "squash", "github", None)),
        (
            "Merge branch 'feature/y' into 'main'",
            "Add Y\n\nSee merge request group/project!56",
            2,
            (56, "Add Y", "merge", "gitlab", "feature/y"),
        ),
        ("Add Z", "See merge request group/sub/project!57", 1, (57, "Add Z", "squash", "gitlab", None)),
        ("Merged in feature/w (pull request #78)", "Add W", 2, (78, "Add W", "merge", "bitbucket", "feature/w")),
        ("Merged PR 90: Add V", "", 2, (90, "Add V", "merge", "azure", None)),
    ],
)
def test_what_each_host_writes_when_it_merges(
    subject: str, body: str, parents: int, expected: tuple[object, ...]
) -> None:
    found = changes.read_subject(Commit("a" * 40, ["b" * 40] * parents, "x", 0, subject, body))
    assert found is not None
    assert (found.number, found.title, found.kind, found.provider, found.branch) == expected


@pytest.mark.parametrize(
    "subject", ["Merge branch 'develop' into stage", "Bump version to 1.2", "Fix (#notanumber)", "Merge pull request"]
)
def test_what_is_not_a_pull_request(subject: str) -> None:
    assert changes.read_subject(Commit("a" * 40, ["b" * 40, "c" * 40], "x", 0, subject, "")) is None


def test_a_merge_commit_ending_in_a_number_is_not_a_squash() -> None:
    # "Merge branch 'x' (#5)" has two parents: a squash has one
    commit = Commit("a" * 40, ["b" * 40, "c" * 40], "x", 0, "Merge branch 'x' into y (#5)", "")
    assert changes.read_subject(commit) is None


def test_links_follow_the_host() -> None:
    assert changes.link_for("github", "github.com", "acme/app", 5) == "https://github.com/acme/app/pull/5"
    assert (
        changes.link_for("gitlab", "gitlab.example.com", "g/s/app", 5)
        == "https://gitlab.example.com/g/s/app/-/merge_requests/5"
    )
    assert (
        changes.link_for("bitbucket", "bitbucket.org", "acme/app", 5)
        == "https://bitbucket.org/acme/app/pull-requests/5"
    )
    assert changes.link_for("azure", "dev.azure.com", "acme/app", 5) is None
    assert changes.link_for(None, "example.com", "acme/app", 5) is None


def test_an_empty_range(flow: Sandbox) -> None:
    found = changes.find(flow.repo, "main", "stage", Config())
    assert found.commits == [] and found.pull_requests == [] and found.direct == []


def test_long_lived_branches_can_be_configured(flow: Sandbox) -> None:
    flow.feature("integration", {"a.py": "1\n"})
    flow.pull_request(1, "integration", "Integration", into="develop")
    promote(flow)

    assert numbers(changes.find(flow.repo, "main", "stage", Config())) == [1]
    custom = Config(long_lived=("main", "stage", "develop", "integration"))
    found = changes.find(flow.repo, "main", "stage", custom)
    assert numbers(found) == [] and len(found.direct) == 1  # its commit came without a pull request of its own
