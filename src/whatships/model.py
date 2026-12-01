"""What a report is made of. Plain data: every renderer reads these, and JSON is these as they are."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

Level = Literal["attention", "check", "info"]
LEVELS: tuple[Level, ...] = ("attention", "check", "info")


@dataclass(slots=True)
class Signal:
    """One thing worth knowing about a change, and how much it matters.

    ``attention``: look at this before promoting. ``check``: fine in most cases, depends on
    something only you know (the size of a table, who still runs the old code). ``info``: for the record.
    """

    level: Level
    code: str  # stable, for filtering and for tests: "drops-column", "edited-applied-migration", ...
    message: str  # one sentence a person can act on


@dataclass(slots=True)
class Commit:
    sha: str
    parents: list[str]
    author: str
    timestamp: int
    subject: str
    body: str

    @property
    def short(self) -> str:
        return self.sha[:8]

    @property
    def is_merge(self) -> bool:
        return len(self.parents) > 1


@dataclass(slots=True)
class PullRequest:
    number: int
    title: str
    kind: Literal["merge", "squash", "rebase"]
    merge_sha: str
    branch: str | None = None  # the source branch, when the merge commit names it
    author: str | None = None  # a login when the host was asked, else the commits' author
    authors: list[str] = field(default_factory=list)
    url: str | None = None
    labels: list[str] = field(default_factory=list)
    tickets: list[str] = field(default_factory=list)
    commits: int = 0
    files: int = 0
    areas: list[str] = field(default_factory=list)
    touches: list[str] = field(default_factory=list)  # "migrations", "infrastructure", "settings"
    inside: int | None = None  # the pull request this one was merged into, when stacked
    reverted_by: int | None = None
    reverts: int | None = None


@dataclass(slots=True)
class DirectCommit:
    """A commit that reached the branch without a pull request."""

    sha: str
    subject: str
    author: str
    files: int = 0
    areas: list[str] = field(default_factory=list)
    touches: list[str] = field(default_factory=list)
    pull_request: int | None = None  # found later by asking the host, for rebase merges


@dataclass(slots=True)
class Operation:
    """One step of a migration, in words."""

    kind: str  # "AddField", "drop_column", "CREATE INDEX", ...
    summary: str
    signals: list[Signal] = field(default_factory=list)
    table: str | None = None  # the table it is on, in lower case, when the reader knows it


@dataclass(slots=True)
class Migration:
    path: str
    framework: str  # "django", "alembic", "sql", "rails", "other"
    status: Literal["added", "modified", "deleted", "renamed"]
    app: str | None = None  # the Django app, or the directory for the others
    name: str = ""
    operations: list[Operation] = field(default_factory=list)
    signals: list[Signal] = field(default_factory=list)  # about the migration as a whole
    pull_requests: list[int] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)

    def all_signals(self) -> list[Signal]:
        return [*self.signals, *(s for op in self.operations for s in op.signals)]

    @property
    def level(self) -> Level:
        return worst(self.all_signals())


@dataclass(slots=True)
class AttributeChange:
    path: str  # "instance_class", "lifecycle.prevent_destroy", "tags.Environment"
    before: str | None
    after: str | None


@dataclass(slots=True)
class InfraChange:
    address: str  # "aws_db_instance.main", "module.vpc", "var.region"
    kind: str  # "resource", "data", "module", "variable", "output", "local", "provider", "settings", ...
    action: Literal["add", "change", "remove", "replace", "move", "read", "import", "forget"]
    module: str  # the directory, or the module path from a plan
    file: str | None = None
    attributes: list[AttributeChange] = field(default_factory=list)
    signals: list[Signal] = field(default_factory=list)
    moved_from: str | None = None
    pull_requests: list[int] = field(default_factory=list)

    @property
    def level(self) -> Level:
        return worst(self.signals)


@dataclass(slots=True)
class Infrastructure:
    source: Literal["files", "plan"] = "files"  # read from the .tf files, or from a plan Terraform made
    changes: list[InfraChange] = field(default_factory=list)
    other_files: list[str] = field(default_factory=list)  # .tfvars, lock files: named, not read into the report
    notes: list[Signal] = field(default_factory=list)


@dataclass(slots=True)
class Setting:
    """An environment variable the code now reads, or no longer reads."""

    name: str
    action: Literal["added", "removed"]
    where: list[str] = field(default_factory=list)  # files, at most a few
    has_default: bool | None = None  # None: could not tell
    documented: bool = False  # present in an example env file
    pull_requests: list[int] = field(default_factory=list)


@dataclass(slots=True)
class WatchedGroup:
    """Files of a kind the team asked to hear about: dependencies, pipelines, images."""

    name: str
    files: list[str] = field(default_factory=list)


@dataclass(slots=True)
class Report:
    base: str  # as given: "main"
    head: str  # as given: "stage"
    base_sha: str
    head_sha: str
    merge_base: str | None
    repository: str | None = None  # "owner/name" when known
    ticket_url: str | None = None  # where a ticket named in a title can be opened, with {ticket} in it
    commits: int = 0
    pull_requests: list[PullRequest] = field(default_factory=list)
    promotions: list[PullRequest] = field(default_factory=list)  # merges between long-lived branches, for context
    direct_commits: list[DirectCommit] = field(default_factory=list)
    migrations: list[Migration] = field(default_factory=list)
    infrastructure: Infrastructure = field(default_factory=Infrastructure)
    settings: list[Setting] = field(default_factory=list)
    watched: list[WatchedGroup] = field(default_factory=list)
    behind: list[Commit] = field(default_factory=list)  # on the base and not on the head: hotfixes not merged back
    notes: list[Signal] = field(default_factory=list)  # about the promotion as a whole
    files_changed: int = 0
    generated_by: str = ""

    def signals(self) -> list[tuple[str, Signal]]:
        """Every signal with what it is about, most serious first, in the order of the report."""
        found: list[tuple[str, Signal]] = [("this promotion", s) for s in self.notes]
        for migration in self.migrations:
            found += [(migration.path, s) for s in migration.all_signals()]
        found += [("infrastructure", s) for s in self.infrastructure.notes]
        for change in self.infrastructure.changes:
            found += [(change.address, s) for s in change.signals]
        order = {level: index for index, level in enumerate(LEVELS)}
        return sorted(found, key=lambda pair: order[pair[1].level])

    @property
    def level(self) -> Level:
        return worst([s for _, s in self.signals()])

    @property
    def is_empty(self) -> bool:
        return self.commits == 0

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["schema"] = 1
        data["level"] = self.level
        data["counts"] = {
            "commits": self.commits,
            "pull_requests": len(self.pull_requests),
            "direct_commits": len(self.direct_commits),
            "migrations": len(self.migrations),
            "infrastructure_changes": len(self.infrastructure.changes),
            "settings": len(self.settings),
            "attention": sum(1 for _, s in self.signals() if s.level == "attention"),
            "check": sum(1 for _, s in self.signals() if s.level == "check"),
        }
        return data


def worst(signals: list[Signal]) -> Level:
    """The most serious level among ``signals``; ``info`` when there are none."""
    for level in LEVELS:
        if any(s.level == level for s in signals):
            return level
    return "info"
