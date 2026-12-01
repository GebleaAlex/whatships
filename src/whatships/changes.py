"""Which pull requests a range of commits carries, read from the commits themselves.

A promotion is rarely a list of pull requests merged one after another. Feature branches are
merged into ``develop``, ``develop`` into ``stage``, and ``stage`` is what gets promoted, so the
range holds merges inside merges. Three questions are answered here without asking any server:

* which merge commits are pull requests, and which of those only move one long-lived branch
  into another (they are context, not changes);
* which commits each pull request brought, so that a commit belongs to the innermost one;
* which commits arrived without any pull request at all. Those are worth a line of their own.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field

from .config import Config
from .gitrepo import Repo
from .model import Commit, DirectCommit, PullRequest

# What each host writes when it merges. The provider decides the shape of the link.
# A number is at most nine digits: a subject is written by whoever can push, and a longer one is
# no pull request (nor a number Python agrees to read, past a few thousand digits).
_N = r"\d{1,9}(?!\d)"
_GITHUB_MERGE = re.compile(rf"^Merge pull request #({_N}) from (\S+)")
_SQUASH = re.compile(rf"^(.*\S)\s+\(#({_N})\)$")
_GITLAB_MERGE = re.compile(r"^Merge branch '([^']+)' into '([^']+)'")
_GITLAB_REFERENCE = re.compile(rf"^See merge request (?:\S+)?!({_N})\s*$", re.MULTILINE)
_BITBUCKET_MERGE = re.compile(rf"^Merged in (\S+) \(pull request #({_N})\)")
_AZURE_MERGE = re.compile(rf"^Merged PR ({_N}): (.*)$")
_PLAIN_MERGE = re.compile(r"^Merge (?:remote-tracking )?branch '([^']+)'")
_REVERT_BRANCH = re.compile(rf"^revert-({_N})-")
_REVERT_TITLE = re.compile(r'^Revert "(.+)"$')
_REVERTED_SHA = re.compile(r"This reverts commit ([0-9a-f]{7,40})")

# The bookkeeping is a set of ancestors per commit, which grows with the square of the range. A
# range longer than this is a first run against an old branch, not a promotion: only its newest
# commits are read.
MOST_COMMITS = 20_000


@dataclass(slots=True)
class Changes:
    commits: list[Commit] = field(default_factory=list)
    pull_requests: list[PullRequest] = field(default_factory=list)
    promotions: list[PullRequest] = field(default_factory=list)
    direct: list[DirectCommit] = field(default_factory=list)
    files_of: dict[int, set[str]] = field(default_factory=dict)  # pull request -> files
    files_of_commit: dict[str, list[str]] = field(default_factory=dict)  # commit -> files
    owner_of: dict[str, int] = field(default_factory=dict)  # commit -> the pull request that brought it
    provider: str | None = None
    truncated: bool = False

    def pull_requests_touching(self, path: str) -> list[int]:
        return sorted(number for number, files in self.files_of.items() if path in files)


@dataclass(slots=True)
class _Found:
    number: int
    title: str
    kind: str  # "merge" or "squash"
    provider: str
    branch: str | None = None
    owner: str | None = None  # whose repository the branch is in, when the message says


def read_subject(commit: Commit) -> _Found | None:
    """The pull request a commit merges, if its message says so."""
    subject, body = commit.subject, commit.body
    first_line = next((line.strip() for line in body.splitlines() if line.strip()), "")
    if found := _GITHUB_MERGE.match(subject):
        source = found.group(2)
        owner, _, branch = source.partition("/") if "/" in source else ("", "", source)  # "owner/feature/x"
        return _Found(int(found.group(1)), first_line or branch, "merge", "github", branch, owner or None)
    if found := _BITBUCKET_MERGE.match(subject):
        return _Found(int(found.group(2)), first_line or found.group(1), "merge", "bitbucket", found.group(1))
    if found := _AZURE_MERGE.match(subject):
        return _Found(int(found.group(1)), found.group(2).strip(), "merge" if commit.is_merge else "squash", "azure")
    if (found := _GITLAB_MERGE.match(subject)) and (reference := _GITLAB_REFERENCE.search(body)):
        title = first_line if first_line and not first_line.startswith("See merge request") else found.group(1)
        return _Found(int(reference.group(1)), title, "merge", "gitlab", found.group(1))
    if reference := _GITLAB_REFERENCE.search(body):  # a squashed merge request keeps the reference
        return _Found(int(reference.group(1)), subject, "squash", "gitlab")
    if not commit.is_merge and (found := _SQUASH.match(subject)):
        return _Found(int(found.group(2)), found.group(1), "squash", "github")
    return None


def find(
    repo: Repo,
    base: str,
    head: str,
    config: Config,
    *,
    limit: int = MOST_COMMITS,
    owner: str | None = None,
    without_head: bool = False,
) -> Changes:
    """The pull requests and commits of ``base..head``.

    ``owner`` is who the repository belongs to, when known: a branch called ``main`` in somebody's
    fork is a pull request like any other. ``without_head`` leaves the tip itself out, for a
    report on what one merge commit brought in.
    """
    limit = max(1, min(limit, MOST_COMMITS))
    commits = repo.commits(base, head, limit=limit + 2)
    if without_head and commits:
        # the tip is the merge whose content is asked about. When it is a promotion it is only the
        # vehicle; when it is a pull request's own merge it is what names the pull request.
        said = read_subject(commits[0])
        if said is None or (said.kind == "merge" and config.is_long_lived(said.branch)):
            commits = commits[1:]
    changes = Changes(commits=commits[:limit], truncated=len(commits) > limit)
    commits = changes.commits
    if not commits:
        return changes
    files_by_commit = repo.files_by_commit(base, head)
    changes.files_of_commit = files_by_commit
    index = {commit.sha: position for position, commit in enumerate(commits)}

    # ancestors[i]: the commits of the range reachable from commit i, itself included, as bits.
    # The list is children first, so walking it backwards meets every parent before its children.
    ancestors = [0] * len(commits)
    for position in range(len(commits) - 1, -1, -1):
        reach = 1 << position
        for parent in commits[position].parents:
            if parent in index:
                reach |= ancestors[index[parent]]
        ancestors[position] = reach

    def brought(commit: Commit, found: _Found) -> int:
        """The commits a merge added to the branch it was merged into."""
        position = index[commit.sha]
        if found.kind == "squash" or len(commit.parents) < 2:
            return 1 << position
        mainline = ancestors[index[commit.parents[0]]] if commit.parents[0] in index else 0
        merged_in = 0
        for parent in commit.parents[1:]:
            if parent in index:
                merged_in |= ancestors[index[parent]]
        return merged_in & ~mainline

    is_merge = sum(1 << position for position, commit in enumerate(commits) if commit.is_merge)
    found_in: dict[int, tuple[Commit, _Found, int]] = {}  # number -> merge commit, what it says, its commits
    promotions: dict[int, PullRequest] = {}
    providers: Counter[str] = Counter()
    read = [(commit, found) for commit in commits if (found := read_subject(commit)) is not None]
    # whose repository this is: the one named, or the owner most merges come from
    owners = Counter(found.owner.lower() for _, found in read if found.owner)
    home = owner.lower() if owner else (owners.most_common(1)[0][0] if owners else None)
    for commit, found in read:
        providers[found.provider] += 1
        from_a_fork = found.owner is not None and home is not None and found.owner.lower() != home
        if found.kind == "merge" and config.is_long_lived(found.branch) and not from_a_fork:
            promotions.setdefault(
                found.number, PullRequest(found.number, found.title, "merge", commit.sha, branch=found.branch)
            )
            continue
        owned = brought(commit, found)
        if found.number in found_in:  # the same number twice: a merge and its cherry-pick. One entry.
            first, what, already = found_in[found.number]
            found_in[found.number] = (first, what, already | owned)
        else:
            found_in[found.number] = (commit, found, owned)
    changes.provider = providers.most_common(1)[0][0] if providers else None
    changes.promotions = list(promotions.values())

    # A commit belongs to the smallest pull request that contains it: the one it was written for.
    by_size = sorted(found_in.items(), key=lambda item: (item[1][2].bit_count(), -index[item[1][0].sha]))
    assigned = 0
    owned_by: dict[int, int] = {}  # position -> pull request number
    for number, (_, _, owned) in by_size:
        mine = owned & ~assigned
        assigned |= owned
        while mine:
            lowest = mine & -mine
            owned_by[lowest.bit_length() - 1] = number
            mine ^= lowest
    changes.owner_of = {commits[position].sha: number for position, number in owned_by.items()}

    pull_requests: dict[int, PullRequest] = {}
    for number, (commit, found, owned) in found_in.items():
        positions = _positions(owned & ~is_merge)
        authors = Counter(commits[position].author for position in positions)
        files: set[str] = set()
        for position in positions:
            files.update(files_by_commit.get(commits[position].sha, ()))
        changes.files_of[number] = files
        inside = None
        merge_bit = 1 << index[commit.sha]
        for other, (_, _, other_owned) in by_size:
            if other != number and other_owned & merge_bit:
                inside = other  # by_size is smallest first, so this is the closest one around it
                break
        pull_requests[number] = PullRequest(
            number=number,
            title=found.title,
            kind="merge" if found.kind == "merge" else "squash",
            merge_sha=commit.sha,
            branch=found.branch,
            author=authors.most_common(1)[0][0] if authors else commit.author,
            authors=[name for name, _ in authors.most_common()] or [commit.author],
            tickets=config.tickets_in(found.branch, found.title),
            commits=len(positions),
            files=len(files),
            areas=_areas(files, config),
            inside=inside,
        )
    _link_reverts(pull_requests, commits, changes.owner_of)
    changes.pull_requests = sorted(pull_requests.values(), key=lambda pr: index[pr.merge_sha])

    for position, commit in enumerate(commits):
        if commit.is_merge or position in owned_by:
            continue
        files_list = files_by_commit.get(commit.sha, [])
        changes.direct.append(
            DirectCommit(commit.sha, commit.subject, commit.author, len(files_list), _areas(set(files_list), config))
        )
    return changes


def _positions(bits: int) -> list[int]:
    positions = []
    while bits:
        lowest = bits & -bits
        positions.append(lowest.bit_length() - 1)
        bits ^= lowest
    return positions


def _areas(files: set[str] | list[str], config: Config, *, most: int = 4) -> list[str]:
    """The parts of the code a set of files is in, the most touched first; ties go by name."""
    counted = Counter(config.area_of(path) for path in files)
    return [name for name, _ in sorted(counted.items(), key=lambda item: (-item[1], item[0]))[:most]]


def _link_reverts(pull_requests: dict[int, PullRequest], commits: list[Commit], owner_of: dict[str, int]) -> None:
    """Mark a pull request that another one in the same range takes back: together they ship nothing."""
    by_title = {pr.title: pr.number for pr in pull_requests.values()}
    shas = {commit.sha: commit for commit in commits}

    def link(reverting: int, reverted: int) -> None:
        if reverting != reverted and reverted in pull_requests and reverting in pull_requests:
            pull_requests[reverted].reverted_by = reverting
            pull_requests[reverting].reverts = reverted

    for pr in pull_requests.values():
        if pr.branch and (found := _REVERT_BRANCH.match(pr.branch)):
            link(pr.number, int(found.group(1)))
        elif (found := _REVERT_TITLE.match(pr.title)) and found.group(1) in by_title:
            link(pr.number, by_title[found.group(1)])
    for commit in commits:
        if commit.sha not in owner_of or not (found := _REVERTED_SHA.search(commit.body)):
            continue
        prefix = found.group(1)
        reverted = next((sha for sha in shas if sha.startswith(prefix)), None)
        if reverted and reverted in owner_of:
            link(owner_of[commit.sha], owner_of[reverted])


def link_for(provider: str | None, host: str, slug: str, number: int) -> str | None:
    """Where a pull request can be opened in a browser, when the host's layout is known."""
    if provider == "github":
        return f"https://{host}/{slug}/pull/{number}"
    if provider == "gitlab":
        return f"https://{host}/{slug}/-/merge_requests/{number}"
    if provider == "bitbucket":
        return f"https://{host}/{slug}/pull-requests/{number}"
    return None
