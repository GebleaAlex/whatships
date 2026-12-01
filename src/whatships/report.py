"""Put a report together: one call from two refs to everything that ships between them."""

from __future__ import annotations

import re
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from posixpath import basename

from . import __version__, changes, migrations, settings
from .config import FILE_NAMES, Config, load, matches_any
from .gitrepo import GitError, Repo
from .model import InfraChange, Infrastructure, Report, Signal, WatchedGroup
from .terraform import diff as terraform_diff
from .terraform import plan as terraform_plan

_MOST_BEHIND = 30


@dataclass(slots=True)
class Options:
    plans: dict[str, str] = field(default_factory=dict)  # label -> plan JSON, as terraform show -json printed it
    enrich: Callable[[Report, Repo], None] | None = None  # ask the host for titles, authors, labels
    limit: int = changes.MOST_COMMITS  # commits looked at; a promotion has far fewer
    plan_directories: dict[str, str] = field(default_factory=dict)  # label -> the directory that plan is for
    names: tuple[str, str] | None = None  # what to call the base and the head, when they were given as commits
    without_head: bool = False  # the head is a merge commit and the report is on what it brought in


def build(repo: Repo, base: str, head: str, config: Config | None = None, options: Options | None = None) -> Report:
    """Everything that ``head`` would bring to ``base``.

    ``base`` is what production runs (a branch, a tag, a commit) and ``head`` what is about to
    be promoted. Nothing is fetched, checked out or written.
    """
    config = config if config is not None else load(repo.root)
    options = options or Options()
    base_name, head_name = options.names or (base, head)
    base_sha, head_sha = repo.resolve(base), repo.resolve(head)
    merge_base = repo.merge_base(base_sha, head_sha)
    report = Report(base_name, head_name, base_sha, head_sha, merge_base, generated_by=f"whatships {__version__}")
    report.ticket_url = config.ticket_url
    slug = repo.remote_slug()
    if slug is not None:
        report.repository = slug[1]
    if merge_base is None:
        if repo.is_shallow():
            raise GitError(
                "the clone is shallow, so the history that joins the two branches is not here. "
                "Fetch all of it: `git fetch --unshallow`, or `fetch-depth: 0` in actions/checkout."
            )
        message = f"`{base_name}` and `{head_name}` share no history: everything on `{head_name}` counts as new."
        report.notes.append(Signal("attention", "unrelated-histories", message))
    elif repo.is_shallow():
        message = "The clone is shallow: commits older than what was fetched are missing, so pull requests may be attributed in part. Fetch all of it (`fetch-depth: 0`)."
        report.notes.append(Signal("check", "shallow", message))

    owner = slug[1].split("/")[0] if slug is not None else None
    found = changes.find(
        repo, base_sha, head_sha, config, limit=options.limit, owner=owner, without_head=options.without_head
    )
    report.commits = len(found.commits)
    report.pull_requests = found.pull_requests
    report.promotions = found.promotions
    report.direct_commits = found.direct
    if slug is not None:
        for pull_request in [*report.pull_requests, *report.promotions]:
            pull_request.url = changes.link_for(found.provider, slug[0], slug[1], pull_request.number)
    if found.truncated:
        read = len(found.commits)
        message = f"More than {read:,} commits separate the two: only the newest {read:,} were read for pull requests."
        report.notes.append(Signal("check", "truncated", message))

    old_tree = merge_base or base_sha
    everything = repo.changed_files(old_tree, head_sha)
    files = [c for c in everything if not matches_any(c.path, config.ignore)]
    differs: set[str] | None = None
    if merge_base is not None and merge_base != base_sha:
        # The base has commits of its own. When some of them are this work under another name (a
        # promotion that was squashed, a cherry-pick), production already has it: only what still
        # differs between the two branches is about to ship.
        differs = {
            path for c in repo.changed_files(base_sha, head_sha) for path in (c.path, c.old_path) if path is not None
        }
        files = [c for c in files if c.path in differs or (c.old_path is not None and c.old_path in differs)]
        _mark_shipped(report, found, differs, base_name)
    report.files_changed = len(files)
    touching = found.pull_requests_touching

    report.migrations = migrations.collect(repo, old_tree, head_sha, files, config)
    for migration in report.migrations:
        migration.pull_requests = touching(migration.path)
    report.infrastructure = terraform_diff.collect(repo, old_tree, head_sha, files, config, touching, differs)
    if options.plans:
        loaded = {label: terraform_plan.load(text, label) for label, text in options.plans.items()}
        _use_plans(
            report.infrastructure,
            loaded,
            options.plan_directories,
            lambda directory: terraform_diff.declared(repo, head_sha, directory),
        )
    report.settings = settings.collect(repo, old_tree, head_sha, files, config, touching)
    report.watched = _watched([c.path for c in files], config)
    # looked for among all the files: a configuration that ignores itself is still a changed configuration
    _own_rules(report, repo, old_tree, head_sha, [c.path for c in everything])

    _mark_touches(report, found)
    _notes(report, repo, base_name, head_name, base_sha, head_sha)
    if options.enrich is not None:
        options.enrich(report, repo)
    return report


def _mark_shipped(report: Report, found: changes.Changes, differs: set[str], base_name: str) -> None:
    """Say which pull requests bring nothing the base lacks: all their files are already the same there."""
    shipped = [
        pull_request
        for pull_request in report.pull_requests
        if (touched := found.files_of.get(pull_request.number)) and not touched & differs
    ]
    if not shipped:
        return
    some = ", ".join(f"#{p.number}" for p in shipped[:12]) + (
        f" and {len(shipped) - 12} more" if len(shipped) > 12 else ""
    )
    count = len(shipped)
    message = (
        f"{count} pull request{'s' if count != 1 else ''} listed here change{'s' if count == 1 else ''} only files that "
        f"are already the same on `{base_name}` ({some}): that work reached it some other way, a squashed promotion or "
        "a cherry-pick. The migrations, infrastructure and settings below leave it out."
    )
    report.notes.append(Signal("info", "already-shipped", message))


def _own_rules(report: Report, repo: Repo, old: str, new: str, paths: list[str]) -> None:
    """Say so when the promotion changes the rules this report was made by."""
    changed = [name for name in FILE_NAMES if name in paths]
    if not changed and "pyproject.toml" in paths:
        versions = repo.read_many(old, ["pyproject.toml"]), repo.read_many(new, ["pyproject.toml"])
        tables = [_own_table(version.get("pyproject.toml", "")) for version in versions]
        if tables[0] != tables[1]:
            changed = ["pyproject.toml"]
    if changed:
        message = f"`{changed[0]}` changes in this promotion: what whatships ignores, watches or calls a migration may not be what it was."
        report.notes.append(Signal("check", "rules-changed", message))


def _own_table(text: str) -> object:
    try:
        tool = tomllib.loads(text).get("tool", {})
    except (tomllib.TOMLDecodeError, RecursionError):
        return text
    return tool.get("whatships") if isinstance(tool, dict) else None


_FROM_FILES = ("variable", "tfvar", "provider", "provider-lock", "settings", "backend", "module", "local", "unreadable")


def _use_plans(
    infrastructure: Infrastructure,
    plans: dict[str, terraform_plan.Plan],
    placed: dict[str, str] | None = None,
    declared: Callable[[str], set[str]] | None = None,
) -> None:
    """A plan knows what happens to resources; the files still know what a plan does not show.

    A plan stands in for the files of the directory it was made in, and of that directory only:
    with one plan per stack, a stack without a plan keeps what the files say about it. The
    directory is the one in ``placed`` (``--plan DIR=plan.json``); otherwise it is the one that
    declares what the plan's root module declares (``declared`` says what a directory does).

    Even there, a change read from the files gives way only when the plan accounts for it. A
    plan that knows nothing of a resource the files remove, or that still has it, was made from
    other files: what these files say is kept, and the report says the two disagree.
    """
    by_directory: dict[str, list[InfraChange]] = {}
    for change in infrastructure.changes:
        by_directory.setdefault(change.module, []).append(change)

    def touched(directory: str) -> set[str]:
        found = set()
        for change in by_directory[directory]:
            if change.kind in ("resource", "data"):
                found.add(change.address.split("[")[0])
        return found

    def under(directory: str, root: str) -> bool:
        return root == "." or directory == root or directory.startswith(root.rstrip("/") + "/")

    stands_for: dict[str, tuple[str, terraform_plan.Plan, bool]] = {}  # directory -> label, plan, as a module
    for label, plan in plans.items():
        root = (placed or {}).get(label)
        if not root:
            fits = []
            for directory in by_directory:
                now = declared(directory) if declared is not None else set()
                if now and plan.live and plan.live <= now and now <= plan.root:
                    fits.append(directory)
            if len(fits) > 1:
                listed = ", ".join(f"`{d}`" for d in sorted(fits))
                message = f"The plan `{label}` fits more than one directory ({listed}), so what the files say is kept for all of them. Say which it is for: `--plan DIR=FILE`."
                infrastructure.notes.append(Signal("check", "plan-not-placed", message))
                continue
            if not fits:
                if by_directory:
                    message = f"The plan `{label}` was not made in any of the directories whose files changed (none declares what it declares), so it replaces nothing read from them. If it should, say where it was made: `--plan DIR=FILE`."
                    infrastructure.notes.append(Signal("info", "plan-apart", message))
                continue
            root = fits[0]
        if root in by_directory:
            stands_for.setdefault(root, (label, plan, False))
        for directory in by_directory:
            # a module kept beneath the stack is part of it when the plan knows all it touches;
            # another stack that happens to live beneath is not
            names = touched(directory)
            if directory != root and under(directory, root) and names and names <= plan.nested:
                stands_for.setdefault(directory, (label, plan, True))

    kept: list[InfraChange] = []
    apart: dict[str, list[str]] = {}
    for change in infrastructure.changes:
        cover = stands_for.get(change.module)
        if cover is None or change.kind in _FROM_FILES:
            kept.append(change)
        elif not _accounted(change, cover[1], as_module=cover[2]):
            kept.append(change)
            apart.setdefault(cover[0], []).append(change.address)
    for label, addresses in apart.items():
        some = ", ".join(f"`{a}`" for a in addresses[:6]) + (
            f" and {len(addresses) - 6} more" if len(addresses) > 6 else ""
        )
        message = f"The plan `{label}` does not account for {some}, which the files change: it may have been made from another commit, or for another stack. What the files say is kept for {'it' if len(addresses) == 1 else 'them'}."
        infrastructure.notes.append(Signal("check", "plan-mismatch", message))
    left = sorted({c.module for c in kept if c.kind in ("resource", "data") and c.module not in stands_for})
    if left:
        listed = ", ".join(f"`{d}`" for d in left[:8]) + (f" and {len(left) - 8} more" if len(left) > 8 else "")
        message = f"No plan was given for {listed}: what is listed there is read from the files."
        infrastructure.notes.append(Signal("info", "no-plan", message))
    planned = [change for plan in plans.values() for change in plan.infrastructure.changes]
    infrastructure.changes = _ordered([*planned, *kept])
    for plan in plans.values():
        infrastructure.notes += plan.infrastructure.notes
    infrastructure.source = "plan"


def _accounted(change: InfraChange, plan: terraform_plan.Plan, *, as_module: bool) -> bool:
    """Whether ``plan`` says what happens to something the files change, so that the files need not."""
    address = change.address.split("[")[0]
    if change.kind == "output":
        return as_module or change.action != "remove" or address in plan.outputs_gone
    if change.kind == "data":
        return True  # a data source destroys nothing, whatever becomes of it
    if change.kind != "resource":
        return False
    if change.action in ("remove", "forget"):
        return address in plan.gone
    known = plan.nested if as_module else plan.root
    return address in known or (change.moved_from is not None and change.moved_from.split("[")[0] in known)


def _ordered(found: list[InfraChange]) -> list[InfraChange]:
    return sorted(found, key=lambda c: (c.kind not in ("resource", "data"), c.module))


def _watched(paths: list[str], config: Config) -> list[WatchedGroup]:
    groups = []
    for name, patterns in config.watch.items():
        matched = sorted(p for p in paths if matches_any(p, patterns))
        if matched:
            groups.append(WatchedGroup(name, matched))
    return groups


def _mark_touches(report: Report, found: changes.Changes) -> None:
    migration_paths = {m.path for m in report.migrations}
    infra_paths = {c.file for c in report.infrastructure.changes if c.file}
    setting_paths = {path for s in report.settings for path in s.where}

    def touched(files: set[str]) -> list[str]:
        kinds = []
        if files & migration_paths:
            kinds.append("migrations")
        if files & infra_paths or any(basename(f).endswith((".tf", ".tfvars")) for f in files):
            kinds.append("infrastructure")
        if files & setting_paths:
            kinds.append("settings")
        return kinds

    for pull_request in report.pull_requests:
        pull_request.touches = touched(found.files_of.get(pull_request.number, set()))
    files_of_commit = found.files_of_commit
    for commit in report.direct_commits:
        commit.touches = touched(set(files_of_commit.get(commit.sha, ())))


def _notes(report: Report, repo: Repo, base: str, head: str, base_sha: str, head_sha: str) -> None:
    if report.commits == 0:
        if base_sha == head_sha:
            report.notes.append(
                Signal("info", "nothing-to-ship", f"`{base}` and `{head}` are the same commit: nothing to promote.")
            )
        else:
            report.notes.append(
                Signal("info", "nothing-to-ship", f"`{base}` already has everything on `{head}`: nothing to promote.")
            )
        return
    behind = repo.commits(head_sha, base_sha, limit=_MOST_BEHIND + 1)
    # a promotion merged with a merge commit leaves that commit on the base only: not a hotfix
    behind = [
        c
        for c in behind
        if not (
            c.is_merge and all(repo.is_ancestor(p, head_sha) or p in {b.sha for b in behind} for p in c.parents[1:])
        )
    ]
    real = [c for c in behind if not c.is_merge]
    if real:
        report.behind = real[:_MOST_BEHIND]
        many = f"{len(real)}{'+' if len(behind) > _MOST_BEHIND else ''}"
        message = f"`{base}` has {many} commit{'s' if len(real) != 1 else ''} that `{head}` does not (a hotfix, most likely). What was tested on `{head}` did not include {'it' if len(real) == 1 else 'them'}: merge `{base}` back first."
        report.notes.append(Signal("check", "base-ahead", message))
    if report.direct_commits:
        count = len(report.direct_commits)
        report.notes.append(
            Signal(
                "check",
                "direct-commits",
                f"{count} commit{'s' if count != 1 else ''} reached `{head}` without a pull request.",
            )
        )
    reverted = [p for p in report.pull_requests if p.reverted_by is not None]
    if reverted:
        pairs = ", ".join(f"#{p.number} (by #{p.reverted_by})" for p in reverted)
        report.notes.append(Signal("info", "reverted", f"Merged and reverted again inside this promotion: {pairs}."))


_MERGED_BRANCH = re.compile(r"Merge pull request #\d+ from [^/\s]+/(\S+)|Merge (?:remote-tracking )?branch '([^']+)'")


def last_promotion(repo: Repo, base: str, config: Config | None = None) -> str | None:
    """The merge commit of the last promotion into ``base``.

    That is the newest merge of a long-lived branch (``stage`` into ``main``); a hotfix merged
    after it is a pull request, not a promotion. When no merge names such a branch, the newest
    merge of any kind is taken.
    """
    config = config or Config()
    tip = repo.resolve(base)
    out = repo.git("log", "--first-parent", "--merges", "-200", "-z", "--format=%H%x00%s", tip, "--")
    fields = out.split("\0")
    merges = [(fields[i].strip(), fields[i + 1]) for i in range(0, len(fields) - 1, 2)]
    for sha, subject in merges:
        named = _MERGED_BRANCH.match(subject)
        if named and config.is_long_lived((named.group(1) or named.group(2)).removeprefix("origin/")):
            return sha
    return merges[0][0] if merges else None
